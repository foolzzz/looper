import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

export type TaskBoardColumnId = "planned" | "in_progress" | "needs_you" | "waiting" | "done";

export const TASK_BOARD_COLUMNS: readonly TaskBoardColumnId[] = [
  "planned",
  "in_progress",
  "needs_you",
  "waiting",
  "done",
] as const;

export interface TaskBoardActiveWorker {
  dispatch_id: string;
  seat_key: string;
  state: string;
  tool_name?: string | null;
  args_summary?: string | null;
  elapsed_seconds?: number | null;
}

export interface TaskBoardPrStatus {
  number?: number | null;
  label: string;
  ci_state?: "success" | "pending" | "failure" | "unknown" | string;
  url?: string | null;
}

export interface TaskBoardNeedsYouOption {
  key: string;
  label: string;
  description?: string | null;
  recommended?: boolean;
}

export interface TaskBoardNeedsYouPayload {
  item_id: string;
  version: number;
  title: string;
  ask_id?: string | null;
  prompt?: string | null;
  recommended_key?: string | null;
  options: TaskBoardNeedsYouOption[];
}

export interface TaskBoardItem {
  task_id: string;
  title: string;
  requirement?: string | null;
  status: string;
  board_column: TaskBoardColumnId;
  project_id?: string | null;
  project_tag?: string | null;
  bot_id?: string | null;
  bot_tag?: string | null;
  branch?: string | null;
  worktree_key?: string | null;
  execution_host?: string | null;
  active_workers: TaskBoardActiveWorker[];
  active_worker_count: number;
  pr_status?: TaskBoardPrStatus | null;
  diff_changed_files: number;
  needs_you?: TaskBoardNeedsYouPayload | null;
  elapsed_seconds: number | null;
  cost_usd: number | null;
  created_at?: string | null;
  updated_at?: string | null;
  work_item_id?: string | null;
}

export interface TaskBoardColumnsCount {
  planned: number;
  in_progress: number;
  needs_you: number;
  waiting: number;
  done: number;
}

export interface TaskBoardRequest {
  project_id?: string;
  bot_id?: string;
  needs_you_only?: boolean;
  include_done?: boolean;
  search?: string;
  limit?: number;
}

export interface TaskBoardResponse {
  columns: TaskBoardColumnsCount;
  items: TaskBoardItem[];
}

export interface TaskWorkspaceRequest {
  task_id?: string;
  work_item_id?: string;
}

export interface TaskWorkspaceResponse {
  task_id: string;
  title: string;
  requirement?: string | null;
  status: string;
  board_column: TaskBoardColumnId;
  project_id?: string | null;
  project_name?: string | null;
  bot_id?: string | null;
  bot_name?: string | null;
  branch?: string | null;
  work_dir?: string | null;
  worktree_key?: string | null;
  execution_host?: string | null;
  execution_host_kind?: string | null;
  pr_status?: TaskBoardPrStatus | null;
  diff_changed_files: number;
  elapsed_seconds: number | null;
  cost_usd: number | null;
  work_item_id?: string | null;
  needs_you?: TaskBoardNeedsYouPayload | null;
  active_workers: TaskBoardActiveWorker[];
  created_at?: string | null;
  completed_at?: string | null;
  archived?: boolean;
}

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value
      && typeof value === "object"
      && (value as { status?: unknown }).status === "needs_confirmation",
  );
}

export function isDashboardApiUnavailableError(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (err instanceof V1Error) {
    if (err.status === 404 || err.status === 403) return true;
  }
  return false;
}

/**
 * Pure state-machine projection matching RFC section 3.4:
 * `needs_you` > `in_progress` > `waiting` > `planned` > `done`.
 */
export function mapTaskStatusToBoardColumn(
  status: string,
  hasNeedsYou = false,
  activeWorkerCount = 0,
): TaskBoardColumnId {
  if (hasNeedsYou || status === "waiting_user" || status === "awaiting_budget") {
    return "needs_you";
  }
  if (status === "running" || status === "executing" || status === "assigned" || activeWorkerCount > 0) {
    return "in_progress";
  }
  if (status === "waiting" || status === "handing_back") {
    return "waiting";
  }
  if (status === "draft" || status === "pending" || status === "ready" || status === "init") {
    return "planned";
  }
  if (status === "completed" || status === "failed" || status === "cancelled" || status === "stopped") {
    return "done";
  }
  return "planned";
}

export async function fetchTaskBoard(
  req: TaskBoardRequest = {},
  signal?: AbortSignal,
): Promise<TaskBoardResponse> {
  const res = await callV1<TaskBoardResponse>(
    "/api/v1/dashboard/task_board",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  const items = Array.isArray(res.items) ? res.items : [];
  const computed: TaskBoardColumnsCount = {
    planned: 0,
    in_progress: 0,
    needs_you: 0,
    waiting: 0,
    done: 0,
  };
  for (const item of items) {
    const col = item.board_column ?? mapTaskStatusToBoardColumn(item.status, Boolean(item.needs_you), item.active_worker_count ?? 0);
    if (col in computed) computed[col] += 1;
  }
  return {
    columns: res.columns ? { ...computed, ...res.columns } : computed,
    items,
  };
}

export async function fetchTaskWorkspace(
  req: TaskWorkspaceRequest,
  signal?: AbortSignal,
): Promise<TaskWorkspaceResponse> {
  const res = await callV1<TaskWorkspaceResponse>(
    "/api/v1/dashboard/task_workspace",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    ...res,
    active_workers: Array.isArray(res.active_workers) ? res.active_workers : [],
    diff_changed_files: Number(res.diff_changed_files) || 0,
    board_column:
      res.board_column
      ?? mapTaskStatusToBoardColumn(res.status ?? "planned", Boolean(res.needs_you), res.active_workers?.length ?? 0),
  };
}
