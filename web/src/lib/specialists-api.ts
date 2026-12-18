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
  coordinator_mode?: "employee" | "planner" | string;
  // Dimension 1: Efficiency & Parallelism
  end_to_end_wall_clock_ms?: number | null;
  active_wall_clock_ms?: number | null;
  first_worker_queue_ms?: number | null;
  effective_concurrency_ratio?: number | null;
  coordination_tax_pct?: number | null;
  // Dimension 2: Collaboration Health
  room_message_count?: number;
  peer_message_count?: number;
  peer_thread_count?: number;
  peer_resolution_rate?: number | null;
  mention_to_action_p50_ms?: number | null;
  mention_to_action_p95_ms?: number | null;
  avg_thread_rounds?: number | null;
  circuit_break_count?: number;
  ignored_mention_rate?: number | null;
  // Dimension 3: Cost & Cache Economics
  total_cost_usd?: number | null;
  total_tokens?: {
    input?: number;
    output?: number;
    cache_read?: number;
    cache_creation?: number;
  } | null;
  cache_hit_ratio?: number | null;
  wasted_work_pct?: number | null;
  wasted_cost_usd?: number | null;
  // Dimension 4: Outcome Quality
  first_pass_rate?: number | null;
  review_rejection_count?: number;
  review_rejections?: number;
  total_fast_fix_rounds?: number;
  human_interventions?: number;
}

export interface CollaborationModeGroup {
  sample_size: number;
  avg_active_wall_clock_ms?: number | null;
  effective_concurrency_ratio?: number | null;
  coordination_tax_pct?: number | null;
  avg_room_messages?: number | null;
  peer_message_count?: number;
  peer_resolution_rate?: number | null;
  mention_to_action_p50_ms?: number | null;
  circuit_break_count?: number;
  ignored_mention_rate?: number | null;
  first_pass_rate?: number | null;
  review_rejection_count?: number;
  avg_human_interventions?: number | null;
  avg_cost_usd?: number | null;
  cache_hit_ratio?: number | null;
  wasted_work_pct?: number | null;
}

export interface CollaborationOverviewMetrics {
  days: number;
  project_id?: string | null;
  sample_size: number;
  summary: CollaborationModeGroup;
  by_mode?: {
    employee?: CollaborationModeGroup | null;
    planner?: CollaborationModeGroup | null;
  };
  unsupported?: boolean;
}

function asNum(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asInt(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? Math.max(0, Math.round(value)) : 0;
}

function normalizeModeGroup(raw: unknown): CollaborationModeGroup {
  const obj = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const sampleSize = asInt(obj.sample_size ?? obj.task_count ?? obj.tasks ?? 0);
  return {
    sample_size: sampleSize,
    avg_active_wall_clock_ms: asNum(obj.avg_active_wall_clock_ms ?? obj.active_wall_clock_p50_ms),
    effective_concurrency_ratio: asNum(obj.effective_concurrency_ratio ?? obj.avg_ecr),
    coordination_tax_pct: asNum(obj.coordination_tax_pct ?? obj.avg_coordination_tax_pct),
    avg_room_messages: asNum(obj.avg_room_messages ?? obj.room_message_count),
    peer_message_count: asInt(obj.peer_message_count ?? obj.total_peer_messages),
    peer_resolution_rate: asNum(obj.peer_resolution_rate),
    mention_to_action_p50_ms: asNum(obj.mention_to_action_p50_ms),
    circuit_break_count: asInt(obj.circuit_break_count),
    ignored_mention_rate: asNum(obj.ignored_mention_rate),
    first_pass_rate: asNum(obj.first_pass_rate),
    review_rejection_count: asInt(obj.review_rejection_count ?? obj.review_rejections),
    avg_human_interventions: asNum(obj.avg_human_interventions ?? obj.human_interventions),
    avg_cost_usd: asNum(obj.avg_cost_usd ?? obj.total_cost_usd),
    cache_hit_ratio: asNum(obj.cache_hit_ratio),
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
    const reviewRejections = asInt(raw.review_rejection_count ?? raw.review_rejections);
    return {
      task_id: typeof raw.task_id === "string" ? raw.task_id : taskId,
      coordinator_mode: typeof raw.coordinator_mode === "string" ? raw.coordinator_mode : undefined,
      end_to_end_wall_clock_ms: asNum(raw.end_to_end_wall_clock_ms),
      active_wall_clock_ms: asNum(raw.active_wall_clock_ms),
      first_worker_queue_ms: asNum(raw.first_worker_queue_ms),
      effective_concurrency_ratio: asNum(raw.effective_concurrency_ratio),
      coordination_tax_pct: asNum(raw.coordination_tax_pct),
      room_message_count: asInt(raw.room_message_count),
      peer_message_count: asInt(raw.peer_message_count),
      peer_thread_count: asInt(raw.peer_thread_count),
      peer_resolution_rate: asNum(raw.peer_resolution_rate),
      mention_to_action_p50_ms: asNum(raw.mention_to_action_p50_ms),
      mention_to_action_p95_ms: asNum(raw.mention_to_action_p95_ms),
      avg_thread_rounds: asNum(raw.avg_thread_rounds),
      circuit_break_count: asInt(raw.circuit_break_count),
      ignored_mention_rate: asNum(raw.ignored_mention_rate),
      total_cost_usd: asNum(raw.total_cost_usd),
      total_tokens:
        raw.total_tokens && typeof raw.total_tokens === "object"
          ? (raw.total_tokens as TaskCollaborationMetrics["total_tokens"])
          : null,
      cache_hit_ratio: asNum(raw.cache_hit_ratio),
      wasted_work_pct: asNum(raw.wasted_work_pct),
      wasted_cost_usd: asNum(raw.wasted_cost_usd),
      first_pass_rate: asNum(raw.first_pass_rate),
      review_rejection_count: reviewRejections,
      review_rejections: reviewRejections,
      total_fast_fix_rounds: asInt(raw.total_fast_fix_rounds),
      human_interventions: asInt(raw.human_interventions),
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
    const summarySource = raw.summary && typeof raw.summary === "object" ? raw.summary : raw;
    const summary = normalizeModeGroup(summarySource);
    const byModeRaw = (raw.by_mode && typeof raw.by_mode === "object"
      ? raw.by_mode
      : raw.modes && typeof raw.modes === "object"
        ? raw.modes
        : null) as Record<string, unknown> | null;
    const sampleSize = asInt(
      raw.sample_size
        ?? raw.task_count
        ?? summary.sample_size
        ?? ((byModeRaw?.employee ? normalizeModeGroup(byModeRaw.employee).sample_size : 0)
          + (byModeRaw?.planner ? normalizeModeGroup(byModeRaw.planner).sample_size : 0)),
    );
    return {
      days: typeof raw.days === "number" ? raw.days : params?.days ?? 7,
      project_id: typeof raw.project_id === "string" ? raw.project_id : params?.project_id ?? null,
      sample_size: sampleSize,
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
  active_dispatches?: number;
  active_dispatch_id?: string | null;
  memory_version?: number | null;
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
}

export interface CreateSpecialistInput {
  scope: SpecialistScope;
  project_id?: string | null;
  parent_specialist_id?: string | null;
  slug: string;
  display_name: string;
  role_kind?: SpecialistRoleKind;
  role_key?: string;
  charter?: string;
  owned_paths?: string[];
  profile_id?: string | null;
  worktree_mode?: SpecialistWorktreeMode;
  max_concurrency?: number;
  direct_chat_enabled?: boolean;
  memory_distill_mode?: SpecialistMemoryDistillMode;
}

export interface UpdateSpecialistInput {
  specialist_id: string;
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
}

export interface PromoteFromDispatchInput {
  dispatch_id: string;
  scope: SpecialistScope;
  project_id?: string | null;
  slug: string;
  display_name: string;
  owned_paths?: string[];
  charter?: string;
  memory_distill_mode?: SpecialistMemoryDistillMode;
  worktree_mode?: SpecialistWorktreeMode;
}

export interface UpdateSpecialistMemoryInput {
  specialist_id: string;
  sections: Partial<SpecialistMemorySections>;
  base_version?: number;
  diff_summary?: string;
}

export interface ApproveSpecialistMemoryDraftInput {
  specialist_id: string;
  revision_id?: number;
  version?: number;
  base_version?: number;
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
  const obj = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  return {
    architecture_map: typeof obj.architecture_map === "string" ? obj.architecture_map : "",
    build_test_commands: typeof obj.build_test_commands === "string" ? obj.build_test_commands : "",
    known_pitfalls: typeof obj.known_pitfalls === "string" ? obj.known_pitfalls : "",
    recent_decisions: typeof obj.recent_decisions === "string" ? obj.recent_decisions : "",
  };
}

function normalizeSpecialist(raw: Record<string, unknown>): WorkerSpecialist {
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
    active_dispatches: typeof raw.active_dispatches === "number" ? raw.active_dispatches : undefined,
    active_dispatch_id: typeof raw.active_dispatch_id === "string" ? raw.active_dispatch_id : null,
    memory_version: typeof raw.memory_version === "number" ? raw.memory_version : null,
    pending_draft_count: typeof raw.pending_draft_count === "number" ? raw.pending_draft_count : undefined,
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

export async function listSpecialists(
  params?: {
    scope?: SpecialistScope;
    project_id?: string;
    include_global?: boolean;
    include_archived?: boolean;
  },
  signal?: AbortSignal,
): Promise<SpecialistListResult> {
  try {
    const body: Record<string, unknown> = {};
    if (params?.scope) body.scope = params.scope;
    if (params?.project_id) body.project_id = params.project_id;
    if (typeof params?.include_global === "boolean") body.include_global = params.include_global;
    if (typeof params?.include_archived === "boolean") body.include_archived = params.include_archived;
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
    const specRaw = (raw.specialist && typeof raw.specialist === "object"
      ? raw.specialist
      : raw) as Record<string, unknown>;
    const specialist = normalizeSpecialist(specRaw);
    const memory = normalizeMemory(raw.memory ?? specRaw.memory, specialist.id || specialistId);
    const rawRevs = Array.isArray(raw.revisions)
      ? raw.revisions
      : Array.isArray(raw.memory_revisions)
        ? raw.memory_revisions
        : [];
    const revisions = rawRevs
      .map((item) => normalizeRevision(item, specialist.id || specialistId))
      .filter((item): item is SpecialistMemoryRevision => item !== null);
    return { specialist, memory, revisions };
  } catch (err) {
    if (isEndpointUnavailable(err)) return null;
    throw err;
  }
}

export async function createSpecialist(
  input: CreateSpecialistInput,
  signal?: AbortSignal,
): Promise<WorkerSpecialist> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/create", input, { signal }),
  );
  const specRaw = (raw.specialist && typeof raw.specialist === "object" ? raw.specialist : raw) as Record<string, unknown>;
  return normalizeSpecialist(specRaw);
}

export async function updateSpecialist(
  input: UpdateSpecialistInput,
  signal?: AbortSignal,
): Promise<WorkerSpecialist> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/update", input, { signal }),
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
  return {
    specialist_id: typeof raw.specialist_id === "string" ? raw.specialist_id : specialistId,
    archived: raw.archived !== false,
  };
}

export async function promoteFromDispatch(
  input: PromoteFromDispatchInput,
  signal?: AbortSignal,
): Promise<WorkerSpecialist> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/promote_from_dispatch", input, { signal }),
  );
  const specRaw = (raw.specialist && typeof raw.specialist === "object" ? raw.specialist : raw) as Record<string, unknown>;
  return normalizeSpecialist(specRaw);
}

export async function updateSpecialistMemory(
  input: UpdateSpecialistMemoryInput,
  signal?: AbortSignal,
): Promise<SpecialistMemory> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/memory/update", input, { signal }),
  );
  const mem = normalizeMemory(raw.memory ?? raw, input.specialist_id);
  if (!mem) throw new V1Error(500, "invalid", "Invalid specialist memory response");
  return mem;
}

export async function approveSpecialistMemoryDraft(
  input: ApproveSpecialistMemoryDraftInput,
  signal?: AbortSignal,
): Promise<SpecialistMemory> {
  const raw = unwrap(
    await callV1<Record<string, unknown>>("/api/v1/specialists/memory/approve_draft", input, { signal }),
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
    await callV1<Record<string, unknown>>("/api/v1/specialists/memory/rollback", input, { signal }),
  );
  const mem = normalizeMemory(raw.memory ?? raw, input.specialist_id);
  if (!mem) throw new V1Error(500, "invalid", "Invalid specialist memory response");
  return mem;
}

/** Close a direct worker chat session and clean up its worktree.
 * On 409 Conflict (dirty/unmerged worktree, Decision 2-A), returns a structured `DirectChatDirtyConflict`
 * instead of throwing so the UI can display affected files and ask for explicit force confirmation. */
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
      cleaned_worktree: typeof raw.cleaned_worktree === "boolean" ? raw.cleaned_worktree : undefined,
      branch: typeof raw.branch === "string" ? raw.branch : null,
    };
  } catch (err) {
    if (err instanceof V1Error && err.status === 409) {
      const details = err.details ?? {};
      const dirtyFiles = Array.isArray(details.dirty_files)
        ? details.dirty_files.filter((f): f is string => typeof f === "string")
        : Array.isArray(details.files)
          ? details.files.filter((f): f is string => typeof f === "string")
          : [];
      const unmergedCommits = Array.isArray(details.unmerged_commits)
        ? details.unmerged_commits.filter((c): c is string => typeof c === "string")
        : [];
      return {
        conflict: true,
        message: err.message || "Worktree has uncommitted or unmerged changes.",
        branch: typeof details.branch === "string" ? details.branch : null,
        work_dir: typeof details.work_dir === "string" ? details.work_dir : null,
        dirty_files: dirtyFiles,
        unmerged_commits: unmergedCommits,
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
