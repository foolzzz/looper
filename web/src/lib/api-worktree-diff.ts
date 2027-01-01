import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

export type WorktreeDiffFileStatus = "added" | "modified" | "deleted" | "renamed" | "untracked" | string;
export type WorktreeDiffCommentSide = "old" | "new";
export type WorktreeDiffCommentStatus = "open" | "injected" | "resolved" | "dismissed";
export type WorktreeDiffDeliveryMode = "steer" | "queue";
export type WorktreeDiffInjectDeliveryMode = "steer" | "queued";
export type WorktreeDiffDeliveryChannel = "live_worker" | "session_queue" | "none";

export interface WorktreeDiffFileEntry {
  path: string;
  old_path: string | null;
  status: WorktreeDiffFileStatus;
  staged?: boolean;
  additions: number;
  deletions: number;
  binary: boolean;
  truncated: boolean;
  open_comment_count?: number;
}

export interface WorktreeDiffFilesRequest {
  worktree_key: string;
  base_ref?: string;
  include_untracked?: boolean;
  limit?: number;
}

export interface WorktreeDiffFilesResponse {
  worktree_key: string;
  branch: string;
  base_ref: string | null;
  head_sha: string | null;
  files: WorktreeDiffFileEntry[];
  truncated: boolean;
  total_additions: number;
  total_deletions: number;
}

export interface WorktreeDiffHunkLine {
  kind: "context" | "add" | "del";
  old_line: number | null;
  new_line: number | null;
  text: string;
}

export interface WorktreeDiffHunk {
  header: string;
  old_start: number;
  old_count: number;
  new_start: number;
  new_count: number;
  lines: WorktreeDiffHunkLine[];
}

export interface WorktreeDiffFilePatchRequest {
  worktree_key: string;
  file_path: string;
  base_ref?: string;
  mode?: "unified" | "split";
  context_lines?: number;
}

export interface WorktreeDiffFilePatchResponse {
  worktree_key: string;
  file_path: string;
  status: WorktreeDiffFileStatus;
  binary: boolean;
  truncated: boolean;
  truncation_reason: string | null;
  byte_size: number;
  additions: number;
  deletions: number;
  patch: string;
  hunks: WorktreeDiffHunk[];
}

export interface WorktreeDiffComment {
  comment_id: string;
  worktree_key: string;
  file_path: string;
  line_start: number;
  line_end: number;
  side: WorktreeDiffCommentSide;
  body: string;
  code_excerpt: string;
  status: WorktreeDiffCommentStatus;
  session_key: string | null;
  injected_run_id: string | null;
  injected_at: string | null;
  created_by: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface WorktreeDiffCommentCreateRequest {
  worktree_key: string;
  file_path: string;
  line_start: number;
  line_end?: number;
  side: WorktreeDiffCommentSide;
  body: string;
  code_excerpt?: string;
  session_key?: string | null;
}

export interface WorktreeDiffCommentListRequest {
  worktree_key: string;
  file_path?: string;
  status?: WorktreeDiffCommentStatus;
  limit?: number;
}

export interface WorktreeDiffCommentListResponse {
  comments: WorktreeDiffComment[];
  open_count: number;
}

export interface WorktreeDiffCommentUpdateRequest {
  comment_id: string;
  body?: string;
  status?: "open" | "resolved" | "dismissed";
}

export interface WorktreeDiffCommentsInjectRequest {
  worktree_key: string;
  comment_ids?: string[];
  dispatch_id?: string | null;
  session_key?: string | null;
  task_id?: string | null;
  delivery?: WorktreeDiffDeliveryMode;
}

export interface WorktreeDiffCommentsInjectResponse {
  injected_count: number;
  comment_ids: string[];
  injected_run_id: string | null;
  delivery_channel: WorktreeDiffDeliveryChannel;
  delivery_mode: WorktreeDiffInjectDeliveryMode;
  target_dispatch_id: string | null;
  target_session_key: string | null;
  message_preview: string;
}

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value
      && typeof value === "object"
      && (value as { status?: unknown }).status === "needs_confirmation",
  );
}

/**
 * True when `/api/v1/worktree_diff/*` is disabled (`workbench.worktree_diff.enabled = false`,
 * 403 FORBIDDEN / feature_disabled) or not yet available on this server (404 / missing operation).
 */
export function isWorktreeDiffDisabledError(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (err instanceof V1Error) {
    if (err.status === 404 || err.status === 403) return true;
    const msg = (err.message || "").toLowerCase();
    if (msg.includes("feature_disabled") || msg.includes("worktree_diff")) {
      return err.status >= 400 && err.status < 500;
    }
  }
  return false;
}

export async function fetchWorktreeDiffFiles(
  req: WorktreeDiffFilesRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffFilesResponse> {
  const res = await callV1<WorktreeDiffFilesResponse>(
    "/api/v1/worktree_diff/files",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    worktree_key: res.worktree_key ?? req.worktree_key,
    branch: typeof res.branch === "string" ? res.branch : "",
    base_ref: typeof res.base_ref === "string" ? res.base_ref : null,
    head_sha: typeof res.head_sha === "string" ? res.head_sha : null,
    files: Array.isArray(res.files) ? res.files : [],
    truncated: Boolean(res.truncated),
    total_additions: Number(res.total_additions) || 0,
    total_deletions: Number(res.total_deletions) || 0,
  };
}

export async function fetchWorktreeDiffFilePatch(
  req: WorktreeDiffFilePatchRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffFilePatchResponse> {
  const res = await callV1<WorktreeDiffFilePatchResponse>(
    "/api/v1/worktree_diff/file_patch",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    worktree_key: res.worktree_key ?? req.worktree_key,
    file_path: res.file_path ?? req.file_path,
    status: res.status ?? "modified",
    binary: Boolean(res.binary),
    truncated: Boolean(res.truncated),
    truncation_reason: typeof res.truncation_reason === "string" ? res.truncation_reason : null,
    byte_size: Number(res.byte_size) || 0,
    additions: Number(res.additions) || 0,
    deletions: Number(res.deletions) || 0,
    patch: typeof res.patch === "string" ? res.patch : "",
    hunks: Array.isArray(res.hunks) ? res.hunks : [],
  };
}

export async function createWorktreeDiffComment(
  req: WorktreeDiffCommentCreateRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffComment> {
  const res = await callV1<{ comment: WorktreeDiffComment }>(
    "/api/v1/worktree_diff/comment_create",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return res.comment;
}

export async function listWorktreeDiffComments(
  req: WorktreeDiffCommentListRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffCommentListResponse> {
  const res = await callV1<WorktreeDiffCommentListResponse>(
    "/api/v1/worktree_diff/comment_list",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    return { comments: [], open_count: 0 };
  }
  const comments = Array.isArray(res.comments) ? res.comments : [];
  const openCount = typeof res.open_count === "number"
    ? res.open_count
    : comments.filter((c) => c.status === "open").length;
  return { comments, open_count: openCount };
}

export async function updateWorktreeDiffComment(
  req: WorktreeDiffCommentUpdateRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffComment> {
  const res = await callV1<{ comment: WorktreeDiffComment }>(
    "/api/v1/worktree_diff/comment_update",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return res.comment;
}

export async function injectWorktreeDiffComments(
  req: WorktreeDiffCommentsInjectRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffCommentsInjectResponse> {
  const res = await callV1<WorktreeDiffCommentsInjectResponse>(
    "/api/v1/worktree_diff/comments_inject",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    injected_count: Number(res.injected_count) || 0,
    comment_ids: Array.isArray(res.comment_ids) ? res.comment_ids : [],
    injected_run_id: typeof res.injected_run_id === "string" ? res.injected_run_id : null,
    delivery_channel: res.delivery_channel ?? "none",
    delivery_mode: res.delivery_mode === "steer" ? "steer" : "queued",
    target_dispatch_id: typeof res.target_dispatch_id === "string" ? res.target_dispatch_id : null,
    target_session_key: typeof res.target_session_key === "string" ? res.target_session_key : null,
    message_preview: typeof res.message_preview === "string" ? res.message_preview : "",
  };
}
