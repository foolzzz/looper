import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import type {
  WorktreeDiffFilePatchResponse,
  WorktreeDiffFilesResponse,
} from "@/lib/api-worktree-diff";
import { isMissingOperation } from "@/lib/work";

export interface RemoteWorktreeDiffFilesRequest {
  host_id: string;
  worktree_path: string;
  base_ref?: string;
  include_untracked?: boolean;
  limit?: number;
}

export interface RemoteWorktreeFilePatchRequest {
  host_id: string;
  worktree_path: string;
  file_path: string;
  base_ref?: string;
  mode?: "unified" | "split";
  context_lines?: number;
}

export interface RemotePortForwardStartRequest {
  host_id: string;
  remote_port: number;
  task_id?: string | null;
  worktree_key?: string | null;
}

export interface RemotePortForwardEntry {
  forward_id: string;
  host_id: string;
  remote_port: number;
  local_port?: number;
  local_url: string;
  task_id?: string | null;
  worktree_key?: string | null;
  healthy?: boolean;
  started_at?: string | null;
}

export interface RemotePortForwardStopRequest {
  forward_id: string;
}

export interface RemotePortForwardListRequest {
  host_id?: string;
  task_id?: string;
  worktree_key?: string;
}

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value
      && typeof value === "object"
      && (value as { status?: unknown }).status === "needs_confirmation",
  );
}

/**
 * True when `/api/v1/remote_worktree/*` is disabled (`remote_execution.enabled = false` or
 * `remote_execution.worktree_preview.enabled = false` → 403 FORBIDDEN) or unavailable (404).
 */
export function isRemoteWorktreeUnavailableError(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (err instanceof V1Error) {
    if (err.status === 404 || err.status === 403) return true;
    const msg = (err.message || "").toLowerCase();
    if (msg.includes("feature_disabled") || msg.includes("remote_execution") || msg.includes("worktree_preview")) {
      return err.status >= 400 && err.status < 500;
    }
  }
  return false;
}

export async function fetchRemoteWorktreeDiffFiles(
  req: RemoteWorktreeDiffFilesRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffFilesResponse> {
  const res = await callV1<WorktreeDiffFilesResponse>(
    "/api/v1/remote_worktree/diff_files",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    worktree_key: res.worktree_key ?? `${req.host_id}:${req.worktree_path}`,
    branch: typeof res.branch === "string" ? res.branch : "",
    base_ref: typeof res.base_ref === "string" ? res.base_ref : null,
    head_sha: typeof res.head_sha === "string" ? res.head_sha : null,
    files: Array.isArray(res.files) ? res.files : [],
    truncated: Boolean(res.truncated),
    total_additions: Number(res.total_additions) || 0,
    total_deletions: Number(res.total_deletions) || 0,
  };
}

export async function fetchRemoteWorktreeFilePatch(
  req: RemoteWorktreeFilePatchRequest,
  signal?: AbortSignal,
): Promise<WorktreeDiffFilePatchResponse> {
  const res = await callV1<WorktreeDiffFilePatchResponse>(
    "/api/v1/remote_worktree/file_patch",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    worktree_key: res.worktree_key ?? `${req.host_id}:${req.worktree_path}`,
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

export async function startRemotePortForward(
  req: RemotePortForwardStartRequest,
  signal?: AbortSignal,
): Promise<RemotePortForwardEntry> {
  const res = await callV1<RemotePortForwardEntry>(
    "/api/v1/remote_worktree/port_forward_start",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return res;
}

export async function stopRemotePortForward(
  req: RemotePortForwardStopRequest,
  signal?: AbortSignal,
): Promise<{ stopped: boolean; forward_id: string }> {
  const res = await callV1<{ stopped?: boolean; forward_id?: string }>(
    "/api/v1/remote_worktree/port_forward_stop",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    stopped: res.stopped !== false,
    forward_id: res.forward_id ?? req.forward_id,
  };
}

export async function listRemotePortForwards(
  req: RemotePortForwardListRequest = {},
  signal?: AbortSignal,
): Promise<RemotePortForwardEntry[]> {
  const res = await callV1<{ forwards?: RemotePortForwardEntry[]; items?: RemotePortForwardEntry[] } | RemotePortForwardEntry[]>(
    "/api/v1/remote_worktree/port_forward_list",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    return [];
  }
  if (Array.isArray(res)) return res;
  if (Array.isArray(res.forwards)) return res.forwards;
  if (Array.isArray(res.items)) return res.items;
  return [];
}
