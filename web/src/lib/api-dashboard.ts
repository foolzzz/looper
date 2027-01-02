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
  pr_number?: number | null;
  title?: string | null;
  label: string;
  ci_state?: "success" | "pending" | "failure" | "unknown" | string;
  ci_status?: string | null;
  url?: string | null;
}

export interface TaskExecutionHostInfo {
  host_id: string;
  name: string;
  host_kind?: string | null;
  ssh_host?: string | null;
  remote_workdir?: string | null;
  enabled?: boolean;
  last_doctor_status?: string | null;
}

export interface TaskBoardNeedsYouOption {
  key: string;
  label: string;
  description?: string | null;
  recommended?: boolean;
}

export interface TaskBoardNeedsYouPayload {
  item_id: string | null;
  step_id?: string | null;
  source?: "work_item" | "user_gate" | string;
  version?: number | null;
  title: string;
  question?: string | null;
  ask_id?: string | null;
  prompt?: string | null;
  recommended_key?: string | null;
  recommended_index?: number | null;
  multi_select?: boolean;
  allow_free_text?: boolean;
  asks?: Array<Record<string, unknown>>;
  options: TaskBoardNeedsYouOption[];
  since?: string | null;
}

export interface TaskBoardItem {
  card_id?: string;
  task_id: string | null;
  title: string;
  summary?: string | null;
  requirement?: string | null;
  status: string;
  task_status?: string | null;
  work_item_status?: string | null;
  board_column: TaskBoardColumnId;
  project_id?: string | null;
  project_tag?: string | null;
  bot_id?: string | null;
  bot_tag?: string | null;
  branch?: string | null;
  worktree_key?: string | null;
  execution_host?: string | TaskExecutionHostInfo | null;
  active_workers: TaskBoardActiveWorker[];
  active_worker_count: number;
  pr_status?: TaskBoardPrStatus | null;
  diff_changed_files: number;
  open_comment_count?: number;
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
  task_id: string | null;
  title: string;
  summary?: string | null;
  requirement?: string | null;
  status: string;
  task_status?: string | null;
  work_item_status?: string | null;
  board_column: TaskBoardColumnId;
  project_id?: string | null;
  project_name?: string | null;
  project_tag?: string | null;
  bot_id?: string | null;
  bot_name?: string | null;
  bot_tag?: string | null;
  branch?: string | null;
  work_dir?: string | null;
  worktree_key?: string | null;
  execution_host?: string | TaskExecutionHostInfo | null;
  execution_host_kind?: string | null;
  pr_status?: TaskBoardPrStatus | null;
  diff_changed_files: number;
  open_comment_count?: number;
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

export function normalizeExecutionHost(raw: unknown): TaskExecutionHostInfo | null {
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed ? { host_id: trimmed, name: trimmed } : null;
  }
  if (!raw || typeof raw !== "object") return null;
  const rec = raw as Record<string, unknown>;
  const hostId =
    (typeof rec.host_id === "string" && rec.host_id.trim())
    || (typeof rec.id === "string" && rec.id.trim())
    || (typeof rec.name === "string" && rec.name.trim())
    || (typeof rec.ssh_host === "string" && rec.ssh_host.trim())
    || "";
  const name =
    (typeof rec.name === "string" && rec.name.trim())
    || (typeof rec.host_id === "string" && rec.host_id.trim())
    || (typeof rec.ssh_host === "string" && rec.ssh_host.trim())
    || "";
  if (!hostId && !name) return null;
  return {
    host_id: hostId || name,
    name: name || hostId,
    host_kind: typeof rec.host_kind === "string" ? rec.host_kind : null,
    ssh_host: typeof rec.ssh_host === "string" ? rec.ssh_host : null,
    remote_workdir: typeof rec.remote_workdir === "string" ? rec.remote_workdir : null,
    enabled: typeof rec.enabled === "boolean" ? rec.enabled : undefined,
    last_doctor_status: typeof rec.last_doctor_status === "string" ? rec.last_doctor_status : null,
  };
}

function normalizeNeedsYouOptions(
  rawOptions: unknown,
  recommendedIndex: number | null,
): { options: TaskBoardNeedsYouOption[]; recommendedKey: string | null } {
  if (!Array.isArray(rawOptions)) return { options: [], recommendedKey: null };
  const options: TaskBoardNeedsYouOption[] = [];
  let recommendedKey: string | null = null;
  rawOptions.forEach((entry, idx) => {
    if (entry && typeof entry === "object") {
      const rec = entry as Record<string, unknown>;
      const key = String(rec.key ?? rec.id ?? rec.value ?? idx);
      const label = String(rec.label ?? rec.title ?? key);
      const isRec = Boolean(rec.recommended) || (recommendedIndex !== null && idx === recommendedIndex);
      if (isRec && recommendedKey === null) recommendedKey = key;
      options.push({
        key,
        label,
        description: typeof rec.description === "string" && rec.description ? rec.description : null,
        recommended: isRec,
      });
    } else if (typeof entry === "string" && entry.trim()) {
      const key = entry.trim();
      const isRec = recommendedIndex !== null && idx === recommendedIndex;
      if (isRec && recommendedKey === null) recommendedKey = key;
      options.push({ key, label: key, description: null, recommended: isRec });
    }
  });
  return { options, recommendedKey };
}

export function normalizeNeedsYouPayload(raw: unknown): TaskBoardNeedsYouPayload | null {
  if (!raw || typeof raw !== "object") return null;
  const rec = raw as Record<string, unknown>;
  const asks = Array.isArray(rec.asks)
    ? rec.asks.filter((a): a is Record<string, unknown> => Boolean(a && typeof a === "object"))
    : [];
  const firstAsk = asks[0];
  const rawRecIdx =
    typeof rec.recommended_index === "number"
      ? rec.recommended_index
      : typeof firstAsk?.recommended_index === "number"
        ? firstAsk.recommended_index
        : null;
  const sourceOptions = Array.isArray(rec.options) ? rec.options : firstAsk?.options;
  const { options, recommendedKey: inferredRecKey } = normalizeNeedsYouOptions(sourceOptions, rawRecIdx);
  const recommendedKey =
    (typeof rec.recommended_key === "string" && rec.recommended_key.trim())
    || inferredRecKey
    || null;
  const question =
    (typeof rec.question === "string" && rec.question.trim())
    || (typeof firstAsk?.question === "string" && firstAsk.question.trim())
    || null;
  const title =
    (typeof rec.title === "string" && rec.title.trim())
    || question
    || "Needs your decision";
  const prompt =
    (typeof rec.prompt === "string" && rec.prompt.trim())
    || (question && question !== title ? question : null);
  const itemId = typeof rec.item_id === "string" && rec.item_id.trim() ? rec.item_id.trim() : null;
  const stepId = typeof rec.step_id === "string" && rec.step_id.trim() ? rec.step_id.trim() : null;
  const askId =
    (typeof rec.ask_id === "string" && rec.ask_id.trim())
    || (typeof firstAsk?.id === "string" && firstAsk.id.trim())
    || null;
  const version = typeof rec.version === "number" && Number.isFinite(rec.version) ? rec.version : null;
  const source = typeof rec.source === "string" && rec.source.trim() ? rec.source.trim() : undefined;
  const multiSelect = Boolean(rec.multi_select ?? firstAsk?.multi_select ?? false);
  const allowFreeText =
    rec.allow_free_text !== undefined
      ? Boolean(rec.allow_free_text)
      : firstAsk?.allow_free_text !== undefined
        ? Boolean(firstAsk.allow_free_text)
        : source !== "user_gate";

  return {
    item_id: itemId,
    step_id: stepId,
    source,
    version,
    title,
    question,
    ask_id: askId,
    prompt,
    recommended_key: recommendedKey,
    recommended_index: rawRecIdx,
    multi_select: multiSelect,
    allow_free_text: allowFreeText,
    asks,
    options,
    since: typeof rec.since === "string" ? rec.since : null,
  };
}

function normalizePrStatus(raw: unknown): TaskBoardPrStatus | null {
  if (!raw || typeof raw !== "object") return null;
  const rec = raw as Record<string, unknown>;
  const rawNum = rec.number ?? rec.pr_number;
  const num = typeof rawNum === "number" && Number.isFinite(rawNum) ? rawNum : null;
  const rawCiSource =
    typeof rec.ci_state === "string" && rec.ci_state.trim()
      ? rec.ci_state.trim().toLowerCase()
      : typeof rec.ci_status === "string" && rec.ci_status.trim()
        ? rec.ci_status.trim().toLowerCase()
        : undefined;
  let ciState: string | undefined = rawCiSource;
  if (rawCiSource === "passing" || rawCiSource === "passed" || rawCiSource === "green" || rawCiSource === "success") {
    ciState = "success";
  } else if (rawCiSource === "failing" || rawCiSource === "failed" || rawCiSource === "red" || rawCiSource === "error" || rawCiSource === "failure") {
    ciState = "failure";
  } else if (rawCiSource === "pending" || rawCiSource === "running" || rawCiSource === "queued" || rawCiSource === "in_progress") {
    ciState = "pending";
  }
  const title = typeof rec.title === "string" && rec.title.trim() ? rec.title.trim() : null;
  const explicitLabel = typeof rec.label === "string" && rec.label.trim() ? rec.label.trim() : null;
  const label =
    explicitLabel
    || (num !== null && title ? `PR #${num} · ${title}` : num !== null ? `PR #${num}` : title || "PR");
  return {
    number: num,
    pr_number: num,
    title,
    label,
    ci_state: ciState,
    ci_status: typeof rec.ci_status === "string" ? rec.ci_status : null,
    url: typeof rec.url === "string" ? rec.url : null,
  };
}

const ACTIVE_TASK_STATUSES = new Set([
  "running",
  "executing",
  "assigned",
  "pending",
  "planning",
  "verifying",
  "stopping",
  "init",
  "in_progress",
]);

/** Returns true when a task status represents an active / in-flight lifecycle state. */
export function isTaskActiveStatus(status: string): boolean {
  return ACTIVE_TASK_STATUSES.has((status || "").trim().toLowerCase());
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
  const normalized = (status || "").trim().toLowerCase();
  if (hasNeedsYou || normalized === "waiting_user" || normalized === "awaiting_budget") {
    return "needs_you";
  }
  if (
    normalized === "running"
    || normalized === "executing"
    || normalized === "assigned"
    || normalized === "planning"
    || normalized === "verifying"
    || normalized === "stopping"
    || normalized === "in_progress"
    || normalized === "init"
    || activeWorkerCount > 0
  ) {
    return "in_progress";
  }
  if (normalized === "waiting" || normalized === "handing_back") {
    return "waiting";
  }
  if (normalized === "draft" || normalized === "pending" || normalized === "ready") {
    return "planned";
  }
  if (normalized === "completed" || normalized === "failed" || normalized === "cancelled" || normalized === "stopped") {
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
  const rawItems = Array.isArray(res.items) ? res.items : [];
  const items: TaskBoardItem[] = rawItems.map((raw, idx) => {
    const taskId = typeof raw.task_id === "string" && raw.task_id.trim() ? raw.task_id : null;
    const workItemId = typeof raw.work_item_id === "string" && raw.work_item_id.trim() ? raw.work_item_id : null;
    const status = raw.status || raw.task_status || raw.work_item_status || "planned";
    const needsYou = normalizeNeedsYouPayload(raw.needs_you);
    const activeWorkers = Array.isArray(raw.active_workers) ? raw.active_workers : [];
    const activeWorkerCount = typeof raw.active_worker_count === "number" ? raw.active_worker_count : activeWorkers.length;
    return {
      ...raw,
      card_id: raw.card_id || (taskId ? `task:${taskId}` : workItemId ? `work_item:${workItemId}` : `card:${idx}`),
      task_id: taskId,
      work_item_id: workItemId,
      title: typeof raw.title === "string" ? raw.title : (taskId || workItemId || "Untitled"),
      status,
      board_column:
        raw.board_column
        ?? mapTaskStatusToBoardColumn(status, Boolean(needsYou), activeWorkerCount),
      active_workers: activeWorkers,
      active_worker_count: activeWorkerCount,
      diff_changed_files: Number(raw.diff_changed_files) || 0,
      open_comment_count: Number(raw.open_comment_count) || 0,
      pr_status: normalizePrStatus(raw.pr_status),
      needs_you: needsYou,
    };
  });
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
  const activeWorkers = Array.isArray(res.active_workers) ? res.active_workers : [];
  const needsYou = normalizeNeedsYouPayload(res.needs_you);
  const status = res.status || res.task_status || res.work_item_status || "planned";
  return {
    ...res,
    status,
    project_name: res.project_name ?? res.project_tag ?? null,
    bot_name: res.bot_name ?? res.bot_tag ?? null,
    active_workers: activeWorkers,
    diff_changed_files: Number(res.diff_changed_files) || 0,
    open_comment_count: Number(res.open_comment_count) || 0,
    execution_host: normalizeExecutionHost(res.execution_host),
    pr_status: normalizePrStatus(res.pr_status),
    needs_you: needsYou,
    board_column:
      res.board_column
      ?? mapTaskStatusToBoardColumn(status, Boolean(needsYou), activeWorkers.length),
  };
}
