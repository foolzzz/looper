/** Typed API wrappers for 4-dimension collaboration metrics, resident specialists, bounded module memory,
 * and direct worker chat (Wave 1/2 contracts). Gracefully degrades on 404 / unsupported servers. */

import { sendChat, type ChatDelivery, type ChatSendResponse, type ChatTarget } from "@/lib/api";
import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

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

/** True when a Wave 2 endpoint is not yet registered on this server (404 / 501 / missing op). */
export function isEndpointUnavailable(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (!(err instanceof V1Error)) return false;
  if (err.status === 404 || err.status === 501) return true;
  if (err.code === "not_found" && /no post|no get|no operation|unknown/i.test(err.message)) return true;
  return false;
}

// --- 4-Dimension Collaboration Metrics ---

export interface TaskCollaborationMetrics {
  task_id: string;
  project_id?: string | null;
  coordinator_mode?: "employee" | "planner" | string;
  status?: string;
  // Dimension 1: Delivery Speed & Parallelism
  end_to_end_wall_clock_ms?: number | null;
  active_wall_clock_ms?: number | null;
  first_worker_queue_ms?: number | null;
  worker_active_ms?: number | null;
  coordinator_active_ms?: number | null;
  cold_start_ms?: number | null;
  effective_concurrency_ratio?: number | null;
  // Dimension 2: Collaboration Autonomy
  room_message_count?: number;
  peer_message_count?: number;
  peer_thread_count?: number;
  peer_resolved_threads?: number;
  peer_resolution_rate?: number | null;
  mention_to_action_p50_ms?: number | null;
  mention_to_action_p95_ms?: number | null;
  avg_thread_rounds?: number | null;
  circuit_break_count?: number;
  ignored_mention_count?: number;
  ignored_mention_rate?: number | null;
  suppressed_mention_count?: number;
  human_interventions?: number;
  // Dimension 3: Outcome Quality
  first_pass_rate?: number | null;
  review_rejection_count?: number;
  review_rejections?: number;
  total_fast_fix_rounds?: number;
  has_alerts?: boolean;
  // Dimension 4: Cost & Cache Efficiency
  coordination_tax_pct?: number | null;
  total_cost_usd?: number | null;
  total_tokens?: {
    input?: number;
    output?: number;
    cache_read?: number;
    cache_creation?: number;
  } | null;
  cache_hit_ratio?: number | null;
  prompt_cache_hit_rate?: number | null;
  wasted_work_pct?: number | null;
  wasted_cost_usd?: number | null;
}

export interface CollaborationModeGroup {
  sample_size: number;
  low_sample?: boolean;
  avg_active_wall_clock_ms?: number | null;
  effective_concurrency_ratio?: number | null;
  coordination_tax_pct?: number | null;
  room_message_count?: number;
  avg_room_messages?: number | null;
  peer_message_count?: number;
  peer_thread_count?: number;
  peer_resolution_rate?: number | null;
  mention_to_action_p50_ms?: number | null;
  circuit_break_count?: number;
  ignored_mention_count?: number;
  ignored_mention_rate?: number | null;
  suppressed_mention_count?: number;
  first_pass_rate?: number | null;
  review_rejection_count?: number;
  review_rejections?: number;
  total_fast_fix_rounds?: number;
  human_interventions_total?: number;
  avg_human_interventions?: number | null;
  total_cost_usd?: number | null;
  avg_cost_usd?: number | null;
  cache_hit_ratio?: number | null;
  prompt_cache_hit_rate?: number | null;
  wasted_work_pct?: number | null;
}

export interface CollaborationOverviewMetrics {
  days: number;
  project_id?: string | null;
  sample_size: number;
  low_sample?: boolean;
  summary: CollaborationModeGroup;
  by_mode?: {
    employee?: CollaborationModeGroup | null;
    planner?: CollaborationModeGroup | null;
  };
  unsupported?: boolean;
}

function asObj(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asNum(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asInt(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? Math.max(0, Math.round(value)) : 0;
}

function normalizeModeGroup(raw: unknown): CollaborationModeGroup {
  const obj = asObj(raw);
  const sampleSize = asInt(obj.sample_size ?? obj.task_count ?? obj.tasks ?? 0);
  const roomMessageTotal = asNum(obj.room_message_count);
  const explicitAvgRoom = asNum(obj.avg_room_messages);
  const avgRoomMessages =
    explicitAvgRoom !== null
      ? explicitAvgRoom
      : roomMessageTotal !== null && sampleSize > 0
        ? roomMessageTotal / sampleSize
        : null;

  const totalCostUsd = asNum(obj.total_cost_usd);
  const explicitAvgCost = asNum(obj.avg_cost_usd);
  const avgCostUsd =
    explicitAvgCost !== null
      ? explicitAvgCost
      : totalCostUsd !== null && sampleSize > 0
        ? totalCostUsd / sampleSize
        : null;

  const cacheHit = asNum(obj.prompt_cache_hit_rate ?? obj.cache_hit_ratio);
  const reviewRejections = asInt(obj.review_rejections ?? obj.review_rejection_count);
  const humanTotal = asNum(obj.human_interventions_total);
  const explicitHumanAvg = asNum(obj.human_interventions_avg ?? obj.avg_human_interventions);
  const avgHumanInterventions =
    explicitHumanAvg !== null
      ? explicitHumanAvg
      : humanTotal !== null && sampleSize > 0
        ? humanTotal / sampleSize
        : asNum(obj.human_interventions);

  return {
    sample_size: sampleSize,
    low_sample: typeof obj.low_sample === "boolean" ? obj.low_sample : sampleSize < 10,
    avg_active_wall_clock_ms: asNum(obj.avg_active_wall_clock_ms ?? obj.active_wall_clock_p50_ms),
    effective_concurrency_ratio: asNum(obj.effective_concurrency_ratio ?? obj.avg_ecr),
    coordination_tax_pct: asNum(obj.coordination_tax_pct ?? obj.avg_coordination_tax_pct),
    room_message_count: asInt(obj.room_message_count),
    avg_room_messages: avgRoomMessages,
    peer_message_count: asInt(obj.peer_message_count ?? obj.total_peer_messages),
    peer_thread_count: asInt(obj.peer_thread_count),
    peer_resolution_rate: asNum(obj.peer_resolution_rate),
    mention_to_action_p50_ms: asNum(obj.mention_to_action_p50_ms),
    circuit_break_count: asInt(obj.circuit_break_count),
    ignored_mention_count: asInt(obj.ignored_mention_count),
    ignored_mention_rate: asNum(obj.ignored_mention_rate),
    suppressed_mention_count: asInt(obj.suppressed_mention_count),
    first_pass_rate: asNum(obj.first_pass_rate),
    review_rejection_count: reviewRejections,
    review_rejections: reviewRejections,
    total_fast_fix_rounds: asInt(obj.total_fast_fix_rounds),
    human_interventions_total: asInt(obj.human_interventions_total),
    avg_human_interventions: avgHumanInterventions,
    total_cost_usd: totalCostUsd,
    avg_cost_usd: avgCostUsd,
    cache_hit_ratio: cacheHit,
    prompt_cache_hit_rate: cacheHit,
    wasted_work_pct: asNum(obj.wasted_work_pct),
  };
}

export async function fetchTaskCollaborationMetrics(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskCollaborationMetrics | null> {
  try {
    const raw = unwrap(
      await callV1<Record<string, unknown>>(
        "/api/v1/metrics/task_collaboration",
        { task_id: taskId },
        { signal },
      ),
    );
    if (!raw || typeof raw !== "object") return null;

    // Unwrap Wave 2's 4-dimension nested shape `{ delivery_speed, collaboration_autonomy, quality, cost_efficiency }`
    // while keeping backward-compatible fallback to flat top-level keys.
    const speed = asObj(raw.delivery_speed);
    const autonomy = asObj(raw.collaboration_autonomy);
    const quality = asObj(raw.quality);
    const cost = asObj(raw.cost_efficiency);

    const reviewRejections = asInt(
      quality.review_rejections
        ?? quality.review_rejection_count
        ?? raw.review_rejections
        ?? raw.review_rejection_count,
    );
    const circuitBreaks = asInt(autonomy.circuit_break_count ?? raw.circuit_break_count);
    const ignoredMentionRate = asNum(autonomy.ignored_mention_rate ?? raw.ignored_mention_rate);
    const cacheHit = asNum(
      cost.prompt_cache_hit_rate
        ?? cost.cache_hit_ratio
        ?? raw.prompt_cache_hit_rate
        ?? raw.cache_hit_ratio,
    );

    const nestedTokens =
      cost.total_input_tokens !== undefined
      || cost.output_tokens !== undefined
      || cost.cache_read_tokens !== undefined
      || cost.cache_creation_tokens !== undefined
        ? {
            input: asInt(cost.total_input_tokens),
            output: asInt(cost.output_tokens),
            cache_read: asInt(cost.cache_read_tokens),
            cache_creation: asInt(cost.cache_creation_tokens),
          }
        : null;

    return {
      task_id: typeof raw.task_id === "string" ? raw.task_id : taskId,
      project_id: typeof raw.project_id === "string" ? raw.project_id : null,
      coordinator_mode: typeof raw.coordinator_mode === "string" ? raw.coordinator_mode : undefined,
      status: typeof raw.status === "string" ? raw.status : undefined,
      end_to_end_wall_clock_ms: asNum(speed.end_to_end_wall_clock_ms ?? raw.end_to_end_wall_clock_ms),
      active_wall_clock_ms: asNum(speed.active_wall_clock_ms ?? raw.active_wall_clock_ms),
      first_worker_queue_ms: asNum(speed.first_worker_queue_ms ?? raw.first_worker_queue_ms),
      worker_active_ms: asNum(speed.worker_active_ms ?? raw.worker_active_ms),
      coordinator_active_ms: asNum(speed.coordinator_active_ms ?? raw.coordinator_active_ms),
      cold_start_ms: asNum(speed.cold_start_ms ?? raw.cold_start_ms),
      effective_concurrency_ratio: asNum(
        speed.effective_concurrency_ratio ?? raw.effective_concurrency_ratio,
      ),
      room_message_count: asInt(autonomy.room_message_count ?? raw.room_message_count),
      peer_message_count: asInt(autonomy.peer_message_count ?? raw.peer_message_count),
      peer_thread_count: asInt(autonomy.peer_thread_count ?? raw.peer_thread_count),
      peer_resolved_threads: asInt(autonomy.peer_resolved_threads ?? raw.peer_resolved_threads),
      peer_resolution_rate: asNum(autonomy.peer_resolution_rate ?? raw.peer_resolution_rate),
      mention_to_action_p50_ms: asNum(autonomy.mention_to_action_p50_ms ?? raw.mention_to_action_p50_ms),
      mention_to_action_p95_ms: asNum(autonomy.mention_to_action_p95_ms ?? raw.mention_to_action_p95_ms),
      avg_thread_rounds: asNum(autonomy.avg_thread_rounds ?? raw.avg_thread_rounds),
      circuit_break_count: circuitBreaks,
      ignored_mention_count: asInt(autonomy.ignored_mention_count ?? raw.ignored_mention_count),
      ignored_mention_rate: ignoredMentionRate,
      suppressed_mention_count: asInt(autonomy.suppressed_mention_count ?? raw.suppressed_mention_count),
      human_interventions: asInt(autonomy.human_interventions ?? raw.human_interventions),
      first_pass_rate: asNum(quality.first_pass_rate ?? raw.first_pass_rate),
      review_rejection_count: reviewRejections,
      review_rejections: reviewRejections,
      total_fast_fix_rounds: asInt(quality.total_fast_fix_rounds ?? raw.total_fast_fix_rounds),
      has_alerts:
        typeof quality.has_alerts === "boolean"
          ? quality.has_alerts
          : circuitBreaks > 0 || (ignoredMentionRate ?? 0) > 0 || reviewRejections > 0,
      coordination_tax_pct: asNum(cost.coordination_tax_pct ?? raw.coordination_tax_pct),
      total_cost_usd: asNum(cost.total_cost_usd ?? raw.total_cost_usd),
      total_tokens:
        nestedTokens
        ?? (raw.total_tokens && typeof raw.total_tokens === "object"
          ? (raw.total_tokens as TaskCollaborationMetrics["total_tokens"])
          : null),
      cache_hit_ratio: cacheHit,
      prompt_cache_hit_rate: cacheHit,
      wasted_work_pct: asNum(cost.wasted_work_pct ?? raw.wasted_work_pct),
      wasted_cost_usd: asNum(cost.wasted_cost_usd ?? raw.wasted_cost_usd),
    };
  } catch (err) {
    if (isEndpointUnavailable(err)) return null;
    throw err;
  }
}

export async function fetchCollaborationOverview(
  params?: { days?: number; project_id?: string },
  signal?: AbortSignal,
): Promise<CollaborationOverviewMetrics | null> {
  try {
    const body: Record<string, unknown> = {};
    if (typeof params?.days === "number") body.days = params.days;
    if (params?.project_id) body.project_id = params.project_id;
    const raw = unwrap(
      await callV1<Record<string, unknown>>(
        "/api/v1/metrics/collaboration_overview",
        body,
        { signal },
      ),
    );
    if (!raw || typeof raw !== "object") return null;

    // Wave 2 returns top-level `overall` (fallback `summary` / top-level).
    const summarySource =
      raw.overall && typeof raw.overall === "object"
        ? raw.overall
        : raw.summary && typeof raw.summary === "object"
          ? raw.summary
          : raw;
    const summary = normalizeModeGroup(summarySource);
    const byModeRaw = (
      raw.by_mode && typeof raw.by_mode === "object"
        ? raw.by_mode
        : raw.modes && typeof raw.modes === "object"
          ? raw.modes
          : null
    ) as Record<string, unknown> | null;
    const sampleSize = asInt(
      raw.sample_size
        ?? raw.task_count
        ?? summary.sample_size
        ?? ((byModeRaw?.employee ? normalizeModeGroup(byModeRaw.employee).sample_size : 0)
          + (byModeRaw?.planner ? normalizeModeGroup(byModeRaw.planner).sample_size : 0)),
    );
    const lowSample =
      typeof raw.low_sample === "boolean"
        ? raw.low_sample
        : sampleSize > 0 && sampleSize < 10;
    return {
      days: typeof raw.days === "number" ? raw.days : params?.days ?? 7,
      project_id: typeof raw.project_id === "string" ? raw.project_id : params?.project_id ?? null,
      sample_size: sampleSize,
      low_sample: lowSample,
      summary: { ...summary, sample_size: summary.sample_size || sampleSize },
      by_mode: byModeRaw
        ? {
            employee: byModeRaw.employee ? normalizeModeGroup(byModeRaw.employee) : null,
            planner: byModeRaw.planner ? normalizeModeGroup(byModeRaw.planner) : null,
          }
        : undefined,
    };
  } catch (err) {
    if (isEndpointUnavailable(err)) return null;
    throw err;
  }
}

// --- Resident Specialists & 4-Section Bounded Module Memory ---

export type SpecialistScope = "global" | "project";
export type SpecialistListScope = SpecialistScope | "all";
export type SpecialistListStatus = "active" | "archived" | "all";
export type SpecialistRoleKind = "work" | "review";
export type SpecialistWorktreeMode = "shared" | "worktree";
export type SpecialistMemoryDistillMode = "off" | "draft" | "auto";
export type SpecialistMemorySectionKey =
  | "architecture_map"
  | "build_test_commands"
  | "known_pitfalls"
  | "recent_decisions";

export const SPECIALIST_MEMORY_SECTION_LIMITS: Record<SpecialistMemorySectionKey, number> = {
  architecture_map: 2500,
  build_test_commands: 1500,
  known_pitfalls: 2500,
  recent_decisions: 1500,
};

export const SPECIALIST_MEMORY_TOTAL_LIMIT = 8000;

export interface SpecialistMemorySections {
  architecture_map: string;
  build_test_commands: string;
  known_pitfalls: string;
  recent_decisions: string;
}

export interface SpecialistMemory {
  specialist_id: string;
  version: number;
  sections: SpecialistMemorySections;
  rendered_markdown?: string;
  content_sha256?: string;
  last_distilled_dispatch_id?: string | null;
  last_distilled_at?: string | null;
  updated_by?: "system" | "operator" | "distiller" | string;
  updated_at?: string | null;
}

export type SpecialistMemoryRevisionState = "draft" | "applied" | "rejected" | "superseded";

export interface SpecialistMemoryRevision {
  id: number;
  specialist_id: string;
  version: number;
  base_version: number;
  state: SpecialistMemoryRevisionState;
  source_dispatch_id?: string | null;
  source_task_id?: string | null;
  sections: SpecialistMemorySections;
  diff_summary?: string;
  created_at?: string;
}

export interface SpecialistActiveDispatch {
  dispatch_id: string;
  id?: string;
  dispatch_kind?: "task" | "direct_chat" | string;
  state?: string;
  chat_session_id?: string | null;
  memory_version_used?: number | null;
  work_dir?: string | null;
}

export interface WorkerSpecialist {
  id: string;
  scope: SpecialistScope;
  project_id: string | null;
  project_name?: string | null;
  parent_specialist_id?: string | null;
  slug: string;
  display_name: string;
  role_kind: SpecialistRoleKind;
  role_key: string;
  charter: string;
  owned_paths: string[];
  profile_id?: string | null;
  worktree_mode: SpecialistWorktreeMode;
  max_concurrency: number;
  direct_chat_enabled: boolean;
  memory_distill_mode: SpecialistMemoryDistillMode;
  promoted_from_dispatch_id?: string | null;
  archived_at?: string | null;
  created_at?: string;
  updated_at?: string;
  active_dispatch_count?: number;
  active_dispatches?: number;
  active_direct_chat_dispatch_id?: string | null;
  active_direct_chat_session_id?: string | null;
  active_dispatch_id?: string | null;
  memory_version?: number | null;
  memory_updated_at?: string | null;
  has_pending_draft?: boolean;
  pending_draft_count?: number;
}

export interface SpecialistListResult {
  specialists: WorkerSpecialist[];
  unsupported?: boolean;
}

export interface SpecialistDetailResult {
  specialist: WorkerSpecialist;
  memory: SpecialistMemory | null;
  revisions: SpecialistMemoryRevision[];
  active_dispatches: SpecialistActiveDispatch[];
}

export interface CreateSpecialistInput {
  scope: SpecialistScope;
  project_id?: string;
  parent_specialist_id?: string;
  slug: string;
  display_name: string;
  role_kind?: SpecialistRoleKind;
  role_key?: string;
  charter?: string;
  owned_paths?: string[];
  profile_id?: string;
  worktree_mode?: SpecialistWorktreeMode;
  max_concurrency?: number;
  direct_chat_enabled?: boolean;
  memory_distill_mode?: SpecialistMemoryDistillMode;
}

export interface UpdateSpecialistInput {
  specialist_id: string;
  slug?: string;
  display_name?: string;
  role_kind?: SpecialistRoleKind;
  role_key?: string;
  charter?: string;
  owned_paths?: string[];
  profile_id?: string | null;
  worktree_mode?: SpecialistWorktreeMode;
  max_concurrency?: number;
  direct_chat_enabled?: boolean;
  memory_distill_mode?: SpecialistMemoryDistillMode;
  parent_specialist_id?: string | null;
}

export interface PromoteFromDispatchInput {
  dispatch_id: string;
  scope?: SpecialistScope;
  project_id?: string;
  slug?: string;
  display_name?: string;
  owned_paths?: string[];
  charter?: string;
  memory_distill_mode?: SpecialistMemoryDistillMode;
  worktree_mode?: SpecialistWorktreeMode;
  max_concurrency?: number;
  direct_chat_enabled?: boolean;
  trigger_distill?: boolean;
}

export interface UpdateSpecialistMemoryInput {
  specialist_id: string;
  sections: Partial<SpecialistMemorySections>;
  diff_summary?: string;
}

export interface ApproveSpecialistMemoryDraftInput {
  specialist_id: string;
  version: number;
  force?: boolean;
}

export interface RollbackSpecialistMemoryInput {
  specialist_id: string;
  target_version: number;
}

export interface DirectChatDirtyConflict {
  conflict: true;
  message: string;
  branch?: string | null;
  work_dir?: string | null;
  dirty_files: string[];
  unmerged_commits: string[];
}

export interface DirectChatCloseResult {
  closed: true;
  dispatch_id: string;
  state?: string;
  cleaned_worktree?: boolean;
  branch?: string | null;
}

export type CloseDirectWorkerChatOutcome = DirectChatCloseResult | DirectChatDirtyConflict;

export function emptyMemorySections(): SpecialistMemorySections {
  return {
    architecture_map: "",
    build_test_commands: "",
    known_pitfalls: "",
    recent_decisions: "",
  };
}

export function normalizeMemorySections(raw: unknown): SpecialistMemorySections {
  const obj = asObj(raw);
  return {
    architecture_map: typeof obj.architecture_map === "string" ? obj.architecture_map : "",
    build_test_commands: typeof obj.build_test_commands === "string" ? obj.build_test_commands : "",
    known_pitfalls: typeof obj.known_pitfalls === "string" ? obj.known_pitfalls : "",
    recent_decisions: typeof obj.recent_decisions === "string" ? obj.recent_decisions : "",
  };
}

function normalizeActiveDispatch(raw: unknown): SpecialistActiveDispatch | null {
  const obj = asObj(raw);
  const dispatchId =
    typeof obj.dispatch_id === "string" && obj.dispatch_id
      ? obj.dispatch_id
      : typeof obj.id === "string" && obj.id
        ? obj.id
        : "";
  if (!dispatchId) return null;
  return {
    dispatch_id: dispatchId,
    id: dispatchId,
    dispatch_kind: typeof obj.dispatch_kind === "string" ? obj.dispatch_kind : undefined,
    state: typeof obj.state === "string" ? obj.state : undefined,
    chat_session_id: typeof obj.chat_session_id === "string" ? obj.chat_session_id : null,
    memory_version_used: typeof obj.memory_version_used === "number" ? obj.memory_version_used : null,
    work_dir: typeof obj.work_dir === "string" ? obj.work_dir : null,
  };
}

/** Find the active direct_chat dispatch id from a specialist detail response. */
export function resolveActiveDirectChatDispatchId(
  specialist?: WorkerSpecialist | null,
  activeDispatches?: SpecialistActiveDispatch[],
): string | null {
  if (specialist?.active_direct_chat_dispatch_id) return specialist.active_direct_chat_dispatch_id;
  if (specialist?.active_dispatch_id) return specialist.active_dispatch_id;
  const matched = (activeDispatches ?? []).find(
    (d) =>
      d.dispatch_kind === "direct_chat"
      && d.state !== "released"
      && d.state !== "closed"
      && d.state !== "failed",
  );
  return matched?.dispatch_id ?? matched?.id ?? null;
}

function normalizeSpecialist(raw: Record<string, unknown>): WorkerSpecialist {
  const activeCount =
    typeof raw.active_dispatch_count === "number"
      ? raw.active_dispatch_count
      : typeof raw.active_dispatches === "number"
        ? raw.active_dispatches
        : undefined;
  const activeDirectChatId =
    typeof raw.active_direct_chat_dispatch_id === "string"
      ? raw.active_direct_chat_dispatch_id
      : typeof raw.active_dispatch_id === "string"
        ? raw.active_dispatch_id
        : null;
  const hasPendingDraft =
    typeof raw.has_pending_draft === "boolean"
      ? raw.has_pending_draft
      : typeof raw.pending_draft_count === "number"
        ? raw.pending_draft_count > 0
        : false;
  const pendingDraftCount =
    typeof raw.pending_draft_count === "number"
      ? raw.pending_draft_count
      : hasPendingDraft
        ? 1
        : 0;

  return {
    id: String(raw.id ?? raw.specialist_id ?? ""),
    scope: raw.scope === "global" ? "global" : "project",
    project_id: typeof raw.project_id === "string" ? raw.project_id : null,
    project_name: typeof raw.project_name === "string" ? raw.project_name : null,
    parent_specialist_id: typeof raw.parent_specialist_id === "string" ? raw.parent_specialist_id : null,
    slug: String(raw.slug ?? ""),
    display_name: String(raw.display_name ?? raw.slug ?? ""),
    role_kind: raw.role_kind === "review" ? "review" : "work",
    role_key: String(raw.role_key ?? "worker"),
    charter: typeof raw.charter === "string" ? raw.charter : "",
    owned_paths: Array.isArray(raw.owned_paths)
      ? raw.owned_paths.filter((p): p is string => typeof p === "string")
      : [],
    profile_id: typeof raw.profile_id === "string" ? raw.profile_id : null,
    worktree_mode: raw.worktree_mode === "shared" ? "shared" : "worktree",
    max_concurrency: typeof raw.max_concurrency === "number" ? raw.max_concurrency : 2,
    direct_chat_enabled: raw.direct_chat_enabled !== false,
    memory_distill_mode:
      raw.memory_distill_mode === "off" || raw.memory_distill_mode === "draft"
        ? raw.memory_distill_mode
        : "auto",
    promoted_from_dispatch_id:
      typeof raw.promoted_from_dispatch_id === "string" ? raw.promoted_from_dispatch_id : null,
    archived_at: typeof raw.archived_at === "string" ? raw.archived_at : null,
    created_at: typeof raw.created_at === "string" ? raw.created_at : undefined,
    updated_at: typeof raw.updated_at === "string" ? raw.updated_at : undefined,
    active_dispatch_count: activeCount,
    active_dispatches: activeCount,
    active_direct_chat_dispatch_id: activeDirectChatId,
    active_direct_chat_session_id:
      typeof raw.active_direct_chat_session_id === "string" ? raw.active_direct_chat_session_id : null,
    active_dispatch_id: activeDirectChatId,
    memory_version: typeof raw.memory_version === "number" ? raw.memory_version : null,
    memory_updated_at: typeof raw.memory_updated_at === "string" ? raw.memory_updated_at : null,
    has_pending_draft: hasPendingDraft,
    pending_draft_count: pendingDraftCount,
  };
}

function normalizeMemory(raw: unknown, specialistId: string): SpecialistMemory | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  return {
    specialist_id: typeof obj.specialist_id === "string" ? obj.specialist_id : specialistId,
    version: typeof obj.version === "number" ? obj.version : 1,
    sections: normalizeMemorySections(obj.sections),
    rendered_markdown: typeof obj.rendered_markdown === "string" ? obj.rendered_markdown : undefined,
    content_sha256: typeof obj.content_sha256 === "string" ? obj.content_sha256 : undefined,
    last_distilled_dispatch_id:
      typeof obj.last_distilled_dispatch_id === "string" ? obj.last_distilled_dispatch_id : null,
    last_distilled_at: typeof obj.last_distilled_at === "string" ? obj.last_distilled_at : null,
    updated_by: typeof obj.updated_by === "string" ? obj.updated_by : "system",
    updated_at: typeof obj.updated_at === "string" ? obj.updated_at : null,
  };
}

function normalizeRevision(raw: unknown, specialistId: string): SpecialistMemoryRevision | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const id = typeof obj.id === "number" ? obj.id : Number(obj.id ?? obj.version ?? 0);
  const version = typeof obj.version === "number" ? obj.version : Number(obj.version ?? 0);
  const state = obj.state;
  const safeState: SpecialistMemoryRevisionState =
    state === "draft" || state === "applied" || state === "rejected" || state === "superseded"
      ? state
      : "applied";
  return {
    id: Number.isFinite(id) ? id : 0,
    specialist_id: typeof obj.specialist_id === "string" ? obj.specialist_id : specialistId,
    version: Number.isFinite(version) ? version : 0,
    base_version: typeof obj.base_version === "number" ? obj.base_version : 0,
    state: safeState,
    source_dispatch_id: typeof obj.source_dispatch_id === "string" ? obj.source_dispatch_id : null,
    source_task_id: typeof obj.source_task_id === "string" ? obj.source_task_id : null,
    sections: normalizeMemorySections(obj.sections),
    diff_summary: typeof obj.diff_summary === "string" ? obj.diff_summary : "",
    created_at: typeof obj.created_at === "string" ? obj.created_at : undefined,
  };
}

/**
 * List specialists using Wave 2's strict `closed=True` schema:
 * `{ scope?: "global"|"project"|"all", project_id?, status?: "active"|"archived"|"all", role_kind?, manager_id? }`.
 */
export async function listSpecialists(
  params?: {
    scope?: SpecialistListScope;
    project_id?: string;
    status?: SpecialistListStatus;
    role_kind?: SpecialistRoleKind;
    manager_id?: string;
  },
  signal?: AbortSignal,
): Promise<SpecialistListResult> {
  try {
    const body: Record<string, unknown> = {};
    if (params?.scope) body.scope = params.scope;
    if (params?.project_id) body.project_id = params.project_id;
    if (params?.status) body.status = params.status;
    if (params?.role_kind) body.role_kind = params.role_kind;
    if (params?.manager_id) body.manager_id = params.manager_id;
    const raw = unwrap(
      await callV1<{ specialists?: Record<string, unknown>[]; items?: Record<string, unknown>[] }>(
        "/api/v1/specialists/list",
        body,
        { signal },
      ),
    );
    const list = Array.isArray(raw?.specialists)
      ? raw.specialists
      : Array.isArray(raw?.items)
        ? raw.items
        : [];
    return {
      specialists: list.map(normalizeSpecialist).filter((s) => Boolean(s.id)),
    };
  } catch (err) {
    if (isEndpointUnavailable(err)) {
      return { specialists: [], unsupported: true };
    }
    throw err;
  }
}

export async function getSpecialist(
  specialistId: string,
  signal?: AbortSignal,
): Promise<SpecialistDetailResult | null> {
  try {
    const raw = unwrap(
      await callV1<Record<string, unknown>>(
        "/api/v1/specialists/get",
        { specialist_id: specialistId },
        { signal },
      ),
    );
    if (!raw || typeof raw !== "object") return null;
    const specRaw = (
      raw.specialist && typeof raw.specialist === "object" ? raw.specialist : raw
    ) as Record<string, unknown>;
    const activeDispatches = Array.isArray(raw.active_dispatches)
      ? raw.active_dispatches
          .map(normalizeActiveDispatch)
          .filter((d): d is SpecialistActiveDispatch => d !== null)
      : [];
    const specialist = normalizeSpecialist(specRaw);
    const resolvedDirectChatId = resolveActiveDirectChatDispatchId(specialist, activeDispatches);
    if (resolvedDirectChatId && !specialist.active_direct_chat_dispatch_id) {
      specialist.active_direct_chat_dispatch_id = resolvedDirectChatId;
      specialist.active_dispatch_id = resolvedDirectChatId;
    }
    const memory = normalizeMemory(raw.memory ?? specRaw.memory, specialist.id || specialistId);
    const rawRevs = Array.isArray(raw.revisions)
      ? raw.revisions
      : Array.isArray(raw.memory_revisions)
        ? raw.memory_revisions
        : [];
    const revisions = rawRevs
      .map((item) => normalizeRevision(item, specialist.id || specialistId))
      .filter((item): item is SpecialistMemoryRevision => item !== null);
    return { specialist, memory, revisions, active_dispatches: activeDispatches };
  } catch (err) {
    if (isEndpointUnavailable(err)) return null;
    throw err;
  }
}

export async function createSpecialist(
  input: CreateSpecialistInput,
  signal?: AbortSignal,
): Promise<WorkerSpecialist> {
  const body: Record<string, unknown> = {
    scope: input.scope,
    slug: input.slug,
    display_name: input.display_name,
  };
  if (input.scope === "project" && input.project_id) body.project_id = input.project_id;
  if (input.parent_specialist_id) body.parent_specialist_id = input.parent_specialist_id;
  if (input.role_kind) body.role_kind = input.role_kind;
  if (input.role_key) body.role_key = input.role_key;
  if (input.charter !== undefined) body.charter = input.charter;
  if (input.owned_paths !== undefined) body.owned_paths = input.owned_paths;
  if (input.profile_id) body.profile_id = input.profile_id;
  if (input.worktree_mode) body.worktree_mode = input.worktree_mode;
  if (typeof input.max_concurrency === "number") body.max_concurrency = input.max_concurrency;
  if (typeof input.direct_chat_enabled === "boolean") body.direct_chat_enabled = input.direct_chat_enabled;
  if (input.memory_distill_mode) body.memory_distill_mode = input.memory_distill_mode;

  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/create", body, { signal }),
  );
  const specRaw = (raw.specialist && typeof raw.specialist === "object" ? raw.specialist : raw) as Record<string, unknown>;
  return normalizeSpecialist(specRaw);
}

export async function updateSpecialist(
  input: UpdateSpecialistInput,
  signal?: AbortSignal,
): Promise<WorkerSpecialist> {
  const body: Record<string, unknown> = { specialist_id: input.specialist_id };
  if (input.slug !== undefined) body.slug = input.slug;
  if (input.display_name !== undefined) body.display_name = input.display_name;
  if (input.role_kind !== undefined) body.role_kind = input.role_kind;
  if (input.role_key !== undefined) body.role_key = input.role_key;
  if (input.charter !== undefined) body.charter = input.charter;
  if (input.owned_paths !== undefined) body.owned_paths = input.owned_paths;
  if (input.profile_id !== undefined) body.profile_id = input.profile_id;
  if (input.worktree_mode !== undefined) body.worktree_mode = input.worktree_mode;
  if (input.max_concurrency !== undefined) body.max_concurrency = input.max_concurrency;
  if (input.direct_chat_enabled !== undefined) body.direct_chat_enabled = input.direct_chat_enabled;
  if (input.memory_distill_mode !== undefined) body.memory_distill_mode = input.memory_distill_mode;
  if (input.parent_specialist_id !== undefined) body.parent_specialist_id = input.parent_specialist_id;

  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/update", body, { signal }),
  );
  const specRaw = (raw.specialist && typeof raw.specialist === "object" ? raw.specialist : raw) as Record<string, unknown>;
  return normalizeSpecialist(specRaw);
}

export async function archiveSpecialist(
  specialistId: string,
  signal?: AbortSignal,
): Promise<{ specialist_id: string; archived: boolean }> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>(
      "/api/v1/specialists/archive",
      { specialist_id: specialistId },
      { signal },
    ),
  );
  const spec = asObj(raw.specialist);
  return {
    specialist_id:
      typeof raw.specialist_id === "string"
        ? raw.specialist_id
        : typeof spec.id === "string"
          ? spec.id
          : specialistId,
    archived: spec.archived_at !== undefined ? Boolean(spec.archived_at) : raw.archived !== false,
  };
}

export async function promoteFromDispatch(
  input: PromoteFromDispatchInput,
  signal?: AbortSignal,
): Promise<WorkerSpecialist> {
  const body: Record<string, unknown> = { dispatch_id: input.dispatch_id };
  if (input.scope) body.scope = input.scope;
  if (input.scope === "project" && input.project_id) body.project_id = input.project_id;
  if (input.slug) body.slug = input.slug;
  if (input.display_name) body.display_name = input.display_name;
  if (input.charter !== undefined) body.charter = input.charter;
  if (input.owned_paths !== undefined) body.owned_paths = input.owned_paths;
  if (input.worktree_mode) body.worktree_mode = input.worktree_mode;
  if (typeof input.max_concurrency === "number") body.max_concurrency = input.max_concurrency;
  if (typeof input.direct_chat_enabled === "boolean") body.direct_chat_enabled = input.direct_chat_enabled;
  if (input.memory_distill_mode) body.memory_distill_mode = input.memory_distill_mode;
  if (typeof input.trigger_distill === "boolean") body.trigger_distill = input.trigger_distill;

  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/promote_from_dispatch", body, { signal }),
  );
  const specRaw = (raw.specialist && typeof raw.specialist === "object" ? raw.specialist : raw) as Record<string, unknown>;
  return normalizeSpecialist(specRaw);
}

/** Strict `closed=True` schema: `{ specialist_id, sections, diff_summary? }`. */
export async function updateSpecialistMemory(
  input: UpdateSpecialistMemoryInput,
  signal?: AbortSignal,
): Promise<SpecialistMemory> {
  const body: Record<string, unknown> = {
    specialist_id: input.specialist_id,
    sections: input.sections,
  };
  if (input.diff_summary !== undefined) body.diff_summary = input.diff_summary;

  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/memory/update", body, { signal }),
  );
  const mem = normalizeMemory(raw.memory ?? raw, input.specialist_id);
  if (!mem) throw new V1Error(500, "invalid", "Invalid specialist memory response");
  return mem;
}

/** Strict `closed=True` schema: `{ specialist_id, version, force? }`. */
export async function approveSpecialistMemoryDraft(
  input: ApproveSpecialistMemoryDraftInput,
  signal?: AbortSignal,
): Promise<SpecialistMemory> {
  const body: Record<string, unknown> = {
    specialist_id: input.specialist_id,
    version: input.version,
  };
  if (typeof input.force === "boolean") body.force = input.force;

  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/memory/approve_draft", body, { signal }),
  );
  const mem = normalizeMemory(raw.memory ?? raw, input.specialist_id);
  if (!mem) throw new V1Error(500, "invalid", "Invalid specialist memory response");
  return mem;
}

export async function rollbackSpecialistMemory(
  input: RollbackSpecialistMemoryInput,
  signal?: AbortSignal,
): Promise<SpecialistMemory> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>(
      "/api/v1/specialists/memory/rollback",
      { specialist_id: input.specialist_id, target_version: input.target_version },
      { signal },
    ),
  );
  const mem = normalizeMemory(raw.memory ?? raw, input.specialist_id);
  if (!mem) throw new V1Error(500, "invalid", "Invalid specialist memory response");
  return mem;
}

function parsePythonStringList(listLiteral: string): string[] {
  const out: string[] = [];
  const re = /'([^']*)'|"([^"]*)"/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(listLiteral)) !== null) {
    const item = (match[1] ?? match[2] ?? "").trim();
    if (item) out.push(item);
  }
  return out;
}

/** Parse dirty/unmerged conflict metadata from Wave 2's formatted 409 error text when `details` is omitted. */
export function parseDirtyConflictFromMessage(message: string): {
  branch: string | null;
  dirty_files: string[];
  unmerged_commits: string[];
} {
  const branchMatch = /\bbranch=([^,)\s]+)/.exec(message);
  const dirtyMatch = /\bdirty_files=\[([^\]]*)\]/.exec(message);
  const unmergedMatch = /\bunmerged_commits=\[([^\]]*)\]/.exec(message);
  return {
    branch: branchMatch ? branchMatch[1].replace(/^['"]|['"]$/g, "") : null,
    dirty_files: dirtyMatch ? parsePythonStringList(dirtyMatch[1]) : [],
    unmerged_commits: unmergedMatch ? parsePythonStringList(unmergedMatch[1]) : [],
  };
}

/** Close a direct worker chat session and clean up its worktree.
 * On 409 Conflict (dirty/unmerged worktree, Decision 2-A), returns a structured `DirectChatDirtyConflict`
 * parsed from either `err.details` or Wave 2's error message text so the UI can display affected files
 * and ask for explicit force confirmation. */
export async function closeDirectWorkerChat(
  input: { dispatch_id: string; force?: boolean },
  signal?: AbortSignal,
): Promise<CloseDirectWorkerChatOutcome> {
  try {
    const raw = unwrap(
      await callV1<Record<string, unknown>>(
        "/api/v1/specialists/direct_chat/close",
        { dispatch_id: input.dispatch_id, ...(input.force ? { force: true } : {}) },
        { signal },
      ),
    );
    return {
      closed: true,
      dispatch_id: typeof raw.dispatch_id === "string" ? raw.dispatch_id : input.dispatch_id,
      state: typeof raw.state === "string" ? raw.state : undefined,
      cleaned_worktree:
        typeof raw.worktree_removed === "boolean"
          ? raw.worktree_removed
          : typeof raw.cleaned_worktree === "boolean"
            ? raw.cleaned_worktree
            : undefined,
      branch: typeof raw.branch === "string" ? raw.branch : null,
    };
  } catch (err) {
    if (err instanceof V1Error && err.status === 409) {
      const details = err.details ?? {};
      const parsedFromMsg = parseDirtyConflictFromMessage(err.message || "");
      const structuredDirty = Array.isArray(details.dirty_files)
        ? details.dirty_files.filter((f): f is string => typeof f === "string")
        : Array.isArray(details.files)
          ? details.files.filter((f): f is string => typeof f === "string")
          : [];
      const structuredUnmerged = Array.isArray(details.unmerged_commits)
        ? details.unmerged_commits.filter((c): c is string => typeof c === "string")
        : [];
      return {
        conflict: true,
        message: err.message || "Worktree has uncommitted or unmerged changes.",
        branch: typeof details.branch === "string" ? details.branch : parsedFromMsg.branch,
        work_dir: typeof details.work_dir === "string" ? details.work_dir : null,
        dirty_files: structuredDirty.length > 0 ? structuredDirty : parsedFromMsg.dirty_files,
        unmerged_commits:
          structuredUnmerged.length > 0 ? structuredUnmerged : parsedFromMsg.unmerged_commits,
      };
    }
    throw err;
  }
}

export type DirectWorkerChatTarget =
  | Extract<ChatTarget, { kind: "live_worker" }>
  | Extract<ChatTarget, { kind: "specialist" }>;

export interface DirectWorkerChatSendResult extends ChatSendResponse {
  dispatch_id?: string;
  session_id?: string;
  memory_version_used?: number | null;
}

export async function sendDirectWorkerChat(params: {
  text: string;
  target: DirectWorkerChatTarget;
  sessionId?: string;
  messageId?: string;
  delivery?: ChatDelivery;
  signal?: AbortSignal;
}): Promise<DirectWorkerChatSendResult> {
  return (await sendChat(
    params.text,
    params.sessionId,
    params.messageId,
    params.target,
    {
      delivery: params.delivery ?? "steer",
      signal: params.signal,
    },
  )) as DirectWorkerChatSendResult;
}
