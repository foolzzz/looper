import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export interface CompanionRepoInput {
  alias: string;
  path: string;
  default_branch?: string;
  role?: string;
}

export interface CompanionRepo {
  alias: string;
  path: string;
  default_branch: string;
  role: string;
}

export interface WorkspaceGroup {
  project_id: string;
  primary_work_dir: string | null;
  companion_repos: CompanionRepo[];
  worktree_base: string | null;
}

export interface ProvisionedWorktree {
  alias: string;
  repo_path: string;
  worktree_path: string;
  branch: string;
  default_branch: string;
  role: string;
  created_branch: boolean;
}

export interface ProvisionWorktreesResult {
  ok: boolean;
  project_id: string;
  task_slug: string;
  branch: string;
  worktree_base: string;
  worktrees: ProvisionedWorktree[];
  failed_alias: string | null;
  error: string | null;
  rolled_back: string[];
  rollback_errors: string[];
}

export interface RepoFileStatus {
  path: string;
  status:
    | "added"
    | "modified"
    | "deleted"
    | "renamed"
    | "copied"
    | "type_changed"
    | "conflicted"
    | "untracked"
    | "unknown";
  staged: boolean;
}

export interface WorkspaceGroupRepoStatus {
  alias: string;
  role: string;
  is_primary: boolean;
  repo_path: string;
  active_path: string;
  worktree_path: string | null;
  worktree_active: boolean;
  ok: boolean;
  error: string | null;
  branch: string | null;
  default_branch: string;
  staged_count: number;
  unstaged_count: number;
  untracked_count: number;
  dirty_count: number;
  clean: boolean;
  ahead: number;
  behind: number;
  diff_summary: string;
  files: RepoFileStatus[];
}

export interface WorkspaceGroupAggregateStatus {
  project_id: string;
  task_slug: string | null;
  worktree_base: string | null;
  branch_aligned: boolean;
  dirty_repos: number;
  total_repos: number;
  provisioned_count: number;
  repos: WorkspaceGroupRepoStatus[];
}

export interface CleanupRepoResult {
  alias: string;
  worktree_path: string;
  status: "removed" | "not_found" | "refused_dirty" | "error";
  dirty_count: number;
  branch_deleted: boolean;
  error: string | null;
}

export interface CleanupWorktreesResult {
  ok: boolean;
  project_id: string;
  task_slug: string;
  worktree_base: string;
  force: boolean;
  results: CleanupRepoResult[];
}

function unwrap<T>(answer: T | V1PendingConfirmation): T {
  if (
    answer &&
    typeof answer === "object" &&
    "status" in answer &&
    answer.status === "needs_confirmation"
  ) {
    throw new V1Error(202, "needs_confirmation", "Workspace group operation requires confirmation.");
  }
  return answer as T;
}

export async function getWorkspaceGroup(
  params: { project_id?: string; task_id?: string },
  signal?: AbortSignal,
): Promise<WorkspaceGroup> {
  return unwrap(
    await callV1<WorkspaceGroup>("/api/v1/workspace_groups/get", params, { signal }),
  );
}

export async function setWorkspaceGroup(
  params: {
    project_id: string;
    companion_repos: CompanionRepoInput[];
    worktree_base?: string | null;
  },
  signal?: AbortSignal,
): Promise<WorkspaceGroup> {
  return unwrap(
    await callV1<WorkspaceGroup>("/api/v1/workspace_groups/set", params, { signal }),
  );
}

export async function provisionTaskWorktrees(
  params: {
    project_id?: string;
    task_id?: string;
    task_slug?: string;
    branch?: string | null;
    worktree_base?: string | null;
    include_primary?: boolean;
  },
  signal?: AbortSignal,
): Promise<ProvisionWorktreesResult> {
  return unwrap(
    await callV1<ProvisionWorktreesResult>(
      "/api/v1/workspace_groups/provision_task_worktrees",
      params,
      { signal },
    ),
  );
}

export async function aggregateWorkspaceGroupStatus(
  params: {
    project_id?: string;
    task_id?: string;
    task_slug?: string | null;
    worktree_base?: string | null;
  },
  signal?: AbortSignal,
): Promise<WorkspaceGroupAggregateStatus> {
  return unwrap(
    await callV1<WorkspaceGroupAggregateStatus>(
      "/api/v1/workspace_groups/aggregate_status",
      params,
      { signal },
    ),
  );
}

export async function cleanupTaskWorktrees(
  params: {
    project_id?: string;
    task_id?: string;
    task_slug?: string;
    force?: boolean;
    delete_branch?: boolean;
    branch?: string | null;
    worktree_base?: string | null;
    include_primary?: boolean;
  },
  signal?: AbortSignal,
): Promise<CleanupWorktreesResult> {
  return unwrap(
    await callV1<CleanupWorktreesResult>(
      "/api/v1/workspace_groups/cleanup_task_worktrees",
      params,
      { signal },
    ),
  );
}
