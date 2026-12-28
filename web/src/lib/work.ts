import { useCallback, useEffect, useRef, useState } from "react";
import { isExplicitEnglish, type Locale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

/** Shown when `tasks.create_draft` is missing, or the conversations switch is off. */
export const DRAFTS_UNAVAILABLE = "此服务器尚不支持草稿任务";

export const FIND_UNAVAILABLE = "此服务器尚不支持查找任务。";

/** Both statuses keep messages in the requirement until the user explicitly starts the task. */
export function isUnstartedTask(status: string | undefined): boolean {
  return status === "draft" || status === "init";
}

/** Non-running statuses that can be archived directly from Work surfaces. */
export const ARCHIVABLE_TASK_STATUSES = new Set(["draft", "init", "stopped", "failed", "cancelled", "completed"]);

export function isArchivableTaskStatus(status: string | undefined): boolean {
  return Boolean(status && ARCHIVABLE_TASK_STATUSES.has(status));
}

/** `pending` is stored before the task workspace is prepared. `assigned` is not the status a start stores after that
 * preparation (`running` is), so a missing directory here is not a failed read. */
export function awaitingTaskWorkspace(status: string | undefined): boolean {
  return status === "pending" || status === "assigned";
}

export interface WorkTask {
  task_id: string;
  title: string;
  created_at?: string;
  project_id: string | null;
  project_name: string | null;
  status: string;
  group: string;
  last_activity_at: string | null;
  last_seq: number | null;
  waiting_gates: number;
  needs_you: boolean;
  unseen: boolean;
  /** First line of the open gate's question. Null when this row has no unanswered gate. */
  gate_question?: string | null;
}

export interface WorkSchedule {
  schedule_id: string;
  name: string;
  project_id: string | null;
  project_name: string | null;
  enabled: boolean;
  consecutive_failures: number;
  last_success_at: string | null;
  last_task_id: string | null;
  last_status: string | null;
  last_ended_at: string | null;
  running: boolean;
}

export interface WorkListResult {
  items?: WorkTask[];
  schedules?: WorkSchedule[];
  next_cursor: string | null;
  counts?: Record<string, number>;
  /** Tasks that need a reply, across every page of this section. Absent on older responses. */
  needs_you_total?: number;
  /** Failing schedules, across every page. Absent on older responses. */
  failing_total?: number;
}

export interface SelectCandidate {
  task_id: string;
  title: string | null;
  project_name: string | null;
  status: string;
  group: string;
  last_activity_at: string | null;
}

export interface SelectResult {
  kind: "one" | "candidates" | "none";
  task?: SelectCandidate;
  candidates?: SelectCandidate[];
  more?: number;
  searched?: Record<string, unknown>;
  hint?: string;
}

const LAST_PROJECT = "looper.work.last-project";
const SCROLL_KEY = "looper.work.scroll";
const SELECTION_KEY = "looper.work.selection";
const COL_LEFT = "looper.work.col-left";
const COL_RIGHT = "looper.work.col-right";
const LEFT_COLLAPSED = "looper.work.leftCollapsed";
const RIGHT_COLLAPSED = "looper.work.right-collapsed";
const ATTENTION_COLLAPSED = "looper.work.attention-collapsed";
const EXPANDED_PROJECTS = "looper.work.expandedProjects";

/** A stored column width in rem. Missing or unreadable values keep the fallback; out-of-range values clamp. */
export function columnRem(raw: string | null, fallback: number, min: number, max: number): number {
  if (raw === null || raw.trim() === "") return fallback;
  const value = Number(raw);
  if (!Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, value));
}

/** The conversation column stays at least this wide, in CSS pixels, while three columns are on screen. */
export const WORK_CONVERSATION_MIN_PX = 480;

export const WORK_LEFT_COLUMN = { min: 16, max: 28, fallback: 20 };
export const WORK_RIGHT_COLUMN = { min: 16, max: 32, fallback: 18 };

/** Tailwind `w-2` on a column drag handle. */
const COLUMN_HANDLE_REM = 0.5;

export interface FitWorkColumnsInput {
  viewportPx: number;
  rootPx: number;
  leftRem: number;
  rightRem: number;
  /** The left list column is in the row (default true). */
  leftOpen?: boolean;
  /** The right detail column is in the row (three columns, a task is open, and it is not collapsed). */
  rightOpen: boolean;
  /**
   * Pixels already reserved beside the conversation and outside the two drag handles.
   * The manager attention column is 20rem once the viewport places it in the row.
   */
  reservedPx?: number;
}

function finiteNumber(value: number, fallback: number): number {
  return Number.isFinite(value) ? value : fallback;
}

function clampRem(value: number, min: number, max: number, fallback: number): number {
  if (!Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, value));
}

/** Largest 0.1rem whose pixel width does not exceed `px`. */
function floorTenthRem(px: number, root: number): number {
  if (!(root > 0)) return 0;
  return Math.max(0, Math.floor((px / root) * 10 + 1e-6) / 10);
}

/**
 * Fit stored side-column widths into the viewport.
 * Widths that already fit are returned unchanged (still inside their rem range).
 * When they do not, the right column shrinks first, down to its rem minimum, then the left
 * column. If the viewport still cannot hold those minima, the right column shrinks below
 * its minimum, then the left, so the conversation stays at WORK_CONVERSATION_MIN_PX and
 * the page does not scroll sideways. Shrunk widths are floored to 0.1rem.
 */
export function fitWorkColumns(input: FitWorkColumnsInput): { leftRem: number; rightRem: number } {
  const root = finiteNumber(input.rootPx, 16) > 0 ? finiteNumber(input.rootPx, 16) : 16;
  const viewport = Math.max(0, finiteNumber(input.viewportPx, 0));
  const reserved = Math.max(0, finiteNumber(input.reservedPx ?? 0, 0));
  const leftOpen = input.leftOpen !== false;
  const handlePx = COLUMN_HANDLE_REM * root;
  const handles = ((leftOpen ? 1 : 0) + (input.rightOpen ? 1 : 0)) * handlePx;
  const budget = Math.max(0, viewport - WORK_CONVERSATION_MIN_PX - handles - reserved);
  const leftWant = leftOpen
    ? clampRem(input.leftRem, WORK_LEFT_COLUMN.min, WORK_LEFT_COLUMN.max, WORK_LEFT_COLUMN.fallback)
    : 0;
  const rightWant = input.rightOpen
    ? clampRem(input.rightRem, WORK_RIGHT_COLUMN.min, WORK_RIGHT_COLUMN.max, WORK_RIGHT_COLUMN.fallback)
    : 0;
  let leftPx = leftWant * root;
  let rightPx = rightWant * root;
  let overflow = leftPx + rightPx - budget;
  if (overflow <= 0.01) return { leftRem: leftWant, rightRem: rightWant };

  const shrinkToMin = (px: number, minRem: number) => {
    const taken = Math.min(Math.max(0, overflow), Math.max(0, px - minRem * root));
    overflow -= taken;
    return px - taken;
  };
  if (input.rightOpen) rightPx = shrinkToMin(rightPx, WORK_RIGHT_COLUMN.min);
  if (leftOpen) leftPx = shrinkToMin(leftPx, WORK_LEFT_COLUMN.min);
  if (overflow > 0 && input.rightOpen) {
    const taken = Math.min(overflow, rightPx);
    rightPx -= taken;
    overflow -= taken;
  }
  if (overflow > 0 && leftOpen) leftPx = Math.max(WORK_LEFT_COLUMN.min * root, leftPx - overflow);
  return {
    leftRem: leftOpen ? floorTenthRem(leftPx, root) : 0,
    rightRem: input.rightOpen ? floorTenthRem(rightPx, root) : 0,
  };
}

/** Largest 0.1rem one side may be dragged to without pushing the conversation under its minimum. */
export function workColumnDragMax(input: {
  side: "left" | "right";
  viewportPx: number;
  rootPx: number;
  otherRem: number;
  leftOpen?: boolean;
  rightOpen: boolean;
  reservedPx?: number;
}): number {
  const root = finiteNumber(input.rootPx, 16) > 0 ? finiteNumber(input.rootPx, 16) : 16;
  const viewport = Math.max(0, finiteNumber(input.viewportPx, 0));
  const reserved = Math.max(0, finiteNumber(input.reservedPx ?? 0, 0));
  const leftOpen = input.leftOpen !== false;
  const handlePx = COLUMN_HANDLE_REM * root;
  const handles = ((leftOpen ? 1 : 0) + (input.rightOpen ? 1 : 0)) * handlePx;
  const budget = Math.max(0, viewport - WORK_CONVERSATION_MIN_PX - handles - reserved);
  const bounds = input.side === "left" ? WORK_LEFT_COLUMN : WORK_RIGHT_COLUMN;
  const otherPx = Math.max(0, finiteNumber(input.otherRem, 0)) * root;
  const room = Math.max(0, budget - otherPx);
  return floorTenthRem(Math.min(bounds.max * root, room), root);
}

function readStore(store: Storage, key: string): string | null {
  try {
    return store.getItem(key);
  } catch {
    return null;
  }
}

function writeStore(store: Storage, key: string, value: string | null) {
  try {
    if (value === null) store.removeItem(key);
    else store.setItem(key, value);
  } catch {
    // Private mode and disabled storage still leave the page usable.
  }
}

// Remember view shape, not task data: reload re-reads each cursor from the server.
function viewValue<T>(key: string, fallback: T): T {
  try { return JSON.parse(readStore(sessionStorage, `looper.work.${key}`) ?? "null") ?? fallback; }
  catch { return fallback; }
}

type ActivityNote = (taskId: string, seq: number) => void;
const activityNotes = new Set<ActivityNote>();

/** A live activity event for an open task. The work page marks it seen; nothing here reads on a timer. */
export function noteWorkActivity(taskId: string, seq: number): void {
  if (!taskId || !(seq > 0)) return;
  activityNotes.forEach((note) => note(taskId, seq));
}

export function subscribeWorkActivity(note: ActivityNote): () => void {
  activityNotes.add(note);
  return () => { activityNotes.delete(note); };
}

export const workStorage = {
  pages: (key: string): number => Math.max(1, Number(viewValue(`pages.${key}`, 1)) || 1),
  setPages: (key: string, count: number) => writeStore(sessionStorage, `looper.work.pages.${key}`, String(count)),
  filters: (): { project: string; status: string } => {
    const value = viewValue("filters", { project: "", status: "" });
    return { project: typeof value.project === "string" ? value.project : "", status: typeof value.status === "string" ? value.status : "" };
  },
  setFilters: (project: string, status: string) => writeStore(sessionStorage, "looper.work.filters", JSON.stringify({ project, status })),
  lastProject: () => readStore(localStorage, LAST_PROJECT),
  setLastProject: (id: string) => writeStore(localStorage, LAST_PROJECT, id),
  scroll: () => Number(readStore(sessionStorage, SCROLL_KEY) ?? "0") || 0,
  setScroll: (n: number) => writeStore(sessionStorage, SCROLL_KEY, String(n)),
  selection: () => readStore(sessionStorage, SELECTION_KEY),
  setSelection: (value: string) => writeStore(sessionStorage, SELECTION_KEY, value),
  colLeft: () => columnRem(readStore(localStorage, COL_LEFT), 20, 16, 28),
  setColLeft: (rem: number) => writeStore(localStorage, COL_LEFT, String(rem)),
  colRight: () => columnRem(readStore(localStorage, COL_RIGHT), 18, 16, 32),
  setColRight: (rem: number) => writeStore(localStorage, COL_RIGHT, String(rem)),
  leftCollapsed: () => readStore(localStorage, LEFT_COLLAPSED) === "true",
  setLeftCollapsed: (collapsed: boolean) => writeStore(localStorage, LEFT_COLLAPSED, collapsed ? "true" : "false"),
  rightCollapsed: () => readStore(localStorage, RIGHT_COLLAPSED) !== "false",
  setRightCollapsed: (collapsed: boolean) => writeStore(localStorage, RIGHT_COLLAPSED, collapsed ? "true" : "false"),
  attentionCollapsed: () => readStore(localStorage, ATTENTION_COLLAPSED) !== "false",
  setAttentionCollapsed: (collapsed: boolean) => writeStore(localStorage, ATTENTION_COLLAPSED, collapsed ? "true" : "false"),
  managerSession: (managerId = "manager") => readStore(localStorage, managerId === "manager" ? "looper-chat-session-id" : `looper-chat-session-id:${managerId}`),
  setManagerSession: (managerId: string, sessionId: string) =>
    writeStore(localStorage, managerId === "manager" ? "looper-chat-session-id" : `looper-chat-session-id:${managerId}`, sessionId),
  clearManagerSession: (managerId = "manager") =>
    writeStore(localStorage, managerId === "manager" ? "looper-chat-session-id" : `looper-chat-session-id:${managerId}`, null),
  expandedProjects: (): string[] => {
    try {
      const raw = JSON.parse(readStore(localStorage, EXPANDED_PROJECTS) ?? "[]");
      return Array.isArray(raw) ? raw.filter((item): item is string => typeof item === "string" && item.length > 0) : [];
    } catch {
      return [];
    }
  },
  setExpandedProjects: (ids: string[]) =>
    writeStore(localStorage, EXPANDED_PROJECTS, JSON.stringify([...new Set(ids.filter((id) => id.length > 0))])),
};

function done<T>(value: T | V1PendingConfirmation): T {
  if (value && typeof value === "object" && "status" in value && value.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", "此操作需要确认。");
  }
  return value as T;
}

/** An unknown route or tool id. A missing task (`not_found` for one id) is not this. */
export function isMissingOperation(err: unknown): boolean {
  if (!(err instanceof V1Error)) return false;
  const message = err.message.toLowerCase();
  return message.startsWith("no post ") || message.startsWith("no get ") || message.includes("no operation");
}

/**
 * Whether a POST operation is registered. GET is enough: 405 `use POST` means it exists,
 * 404 `no GET …` means it does not. Never POST — `create_draft` would insert a row.
 */
export async function operationExists(path: string, signal?: AbortSignal): Promise<boolean> {
  const response = await fetch(path, {
    method: "GET",
    credentials: "same-origin",
    signal,
    headers: { Accept: "application/json" },
  });
  if (response.status !== 404) return true;
  const body = await response.json().catch(() => null) as { error?: { message?: string } } | null;
  const message = String(body?.error?.message ?? "").toLowerCase();
  return !(message.startsWith("no get ") || message.includes("no operation"));
}

export async function taskConversationsGet(signal?: AbortSignal): Promise<{ enabled: boolean; manager_answers?: boolean }> {
  return done(await callV1<{ enabled: boolean; manager_answers?: boolean }>("/api/v1/task_conversations/get", {}, { signal }));
}

export async function workList(
  body: {
    section: "open" | "ended" | "schedules";
    project_id?: string;
    statuses?: string[];
    cursor?: string | null;
    limit?: number;
  },
  signal?: AbortSignal,
): Promise<WorkListResult> {
  return done(await callV1<WorkListResult>("/api/v1/tasks/work_list", {
    section: body.section,
    ...(body.project_id ? { project_id: body.project_id } : {}),
    ...(body.statuses?.length ? { statuses: body.statuses } : {}),
    ...(body.cursor ? { cursor: body.cursor } : {}),
    ...(body.limit ? { limit: body.limit } : {}),
  }, { signal }));
}

export async function markSeen(taskId: string, seq: number): Promise<void> {
  done(await callV1<unknown>("/api/v1/tasks/mark_seen", { task_id: taskId, seq }));
}

export async function tasksSelect(
  body: { selection?: string; cwd?: string; all?: boolean },
  signal?: AbortSignal,
): Promise<SelectResult> {
  return done(await callV1<SelectResult>("/api/v1/tasks/select", body, { signal }));
}

export async function createDraft(projectId: string): Promise<{ task_id: string; project_id: string }> {
  return done(await callV1<{ task_id: string; project_id: string }>("/api/v1/tasks/create_draft", { project_id: projectId }));
}

export async function archiveTask(taskId: string): Promise<{ task_id?: string; status?: string; archived?: boolean; changed?: boolean; warning?: string | null }> {
  try {
    return done(await callV1<{ task_id?: string; status?: string; archived?: boolean; changed?: boolean; warning?: string | null }>(
      "/api/v1/tasks/archive",
      { task_id: taskId },
    ));
  } catch (err) {
    if (isMissingOperation(err)) {
      return done(await callV1<{ task_id: string; status: string; changed: boolean; warning: string | null }>(
        "/api/v1/tasks/done",
        { task_id: taskId },
      ));
    }
    throw err;
  }
}

export async function unarchiveTask(taskId: string): Promise<{ task_id?: string; status?: string; archived?: boolean }> {
  return done(await callV1<{ task_id?: string; status?: string; archived?: boolean }>(
    "/api/v1/tasks/unarchive",
    { task_id: taskId },
  ));
}

interface RawArchivedTaskRow {
  task_id: string;
  title?: string | null;
  name?: string | null;
  requirement?: string | null;
  created_at?: string;
  project_id?: string | null;
  project_name?: string | null;
  status?: string;
  group?: string;
  last_activity_at?: string | null;
  last_seq?: number | null;
  waiting_gates?: number;
  needs_you?: boolean;
  unseen?: boolean;
  gate_question?: string | null;
}

export async function fetchArchivedTasks(signal?: AbortSignal): Promise<WorkTask[]> {
  try {
    const res = done(await callV1<{ items?: RawArchivedTaskRow[]; tasks?: RawArchivedTaskRow[] }>(
      "/api/v1/tasks/archived_list",
      {},
      { signal },
    ));
    const rows = Array.isArray(res?.items) ? res.items : Array.isArray(res?.tasks) ? res.tasks : [];
    return rows
      .filter((row): row is RawArchivedTaskRow => Boolean(row && typeof row.task_id === "string" && row.task_id))
      .map((row) => ({
        task_id: row.task_id,
        title: row.title || row.name || row.requirement || "",
        created_at: row.created_at,
        project_id: row.project_id ?? null,
        project_name: row.project_name ?? null,
        status: row.status || "archived",
        group: row.group || "archived",
        last_activity_at: row.last_activity_at ?? row.created_at ?? null,
        last_seq: typeof row.last_seq === "number" ? row.last_seq : null,
        waiting_gates: typeof row.waiting_gates === "number" ? row.waiting_gates : 0,
        needs_you: Boolean(row.needs_you),
        unseen: Boolean(row.unseen),
        gate_question: row.gate_question ?? null,
      }));
  } catch (err) {
    if (isMissingOperation(err) || (err instanceof V1Error && err.status === 404)) {
      return [];
    }
    throw err;
  }
}

const NAMED_OPERATOR_SESSION_RE = /^op-[0-9a-f]{32}$/i;

export async function archiveManagerSession(sessionId: string, originManagerId = "manager"): Promise<void> {
  if (NAMED_OPERATOR_SESSION_RE.test(sessionId)) {
    const body = originManagerId === "manager"
      ? { session_id: sessionId }
      : { manager_id: originManagerId, session_id: sessionId };
    done(await callV1<unknown>("/api/v1/manager_sessions/archive", body));
    return;
  }
  done(await callV1<unknown>("/api/v1/operator_chat/update_session", { session_id: sessionId, state: "archived" }));
}

const WORK_STATUS_ZH: Record<string, string> = {
  draft: "草稿", init: "待开始", running: "运行中", assigned: "已分配", planning: "规划中",
  executing: "执行中", verifying: "验证中", stopping: "停止中", waiting: "等待中", pending: "排队中",
  waiting_user: "等你回复", awaiting_budget: "等你决定花费", handing_back: "交回中", completed: "已完成", failed: "失败",
  stopped: "已停止", cancelled: "已取消", queued: "排队中", gating: "检查中", succeeded: "成功",
  interrupted: "已中断", timed_out: "已超时", skipped_overlap: "已跳过：任务重叠",
  skipped_missed: "已跳过：错过时间", skipped_gate: "已跳过：无新内容", gate_failed: "检查失败",
  skipped_budget: "已跳过：每日预算", skipped_busy: "已跳过：管家繁忙",
};

const WORK_STATUS_EN: Record<string, string> = {
  draft: "Draft", init: "Not started", running: "Running", assigned: "Assigned", planning: "Planning",
  executing: "Executing", verifying: "Verifying", stopping: "Stopping", waiting: "Waiting", pending: "Queued",
  waiting_user: "Waiting for your reply", awaiting_budget: "Awaiting budget decision", handing_back: "Handing back",
  completed: "Completed", failed: "Failed", stopped: "Stopped", cancelled: "Cancelled", queued: "Queued",
  gating: "Checking", succeeded: "Succeeded", interrupted: "Interrupted", timed_out: "Timed out",
  skipped_overlap: "Skipped: overlap", skipped_missed: "Skipped: missed window", skipped_gate: "Skipped: nothing new",
  gate_failed: "Check failed", skipped_budget: "Skipped: daily budget", skipped_busy: "Skipped: manager busy",
};

function defaultWorkLocale(): Locale {
  return isExplicitEnglish() ? "en" : "zh";
}

export function workStatusLabel(status: string, locale: Locale = defaultWorkLocale()): string {
  const table = locale === "en" ? WORK_STATUS_EN : WORK_STATUS_ZH;
  return table[status] ?? status;
}

export function formatWhen(iso: string | null, locale: Locale = defaultWorkLocale()): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(locale === "en" ? "en-US" : "zh-CN", {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

export type WorkEmbeddedViewPage =
  | "work-items"
  | "automations"
  | "tasks"
  | "ledger"
  | "schedules"
  | "gates"
  | "history"
  | "dashboard"
  | "messages"
  | "memory"
  | "intents"
  | "incidents";

const WORK_EMBEDDED_VIEW_PAGES = new Set<WorkEmbeddedViewPage>([
  "work-items", "automations", "tasks", "ledger", "schedules", "gates", "history", "dashboard", "messages", "memory", "intents", "incidents",
]);

export type WorkSelection =
  | { kind: "manager"; managerId?: string; sessionId?: string }
  | { kind: "task"; taskId: string; agentId?: string }
  | { kind: "specialist"; specialistId: string; projectId?: string }
  | { kind: "project"; projectId: string; projectSub: string }
  | { kind: "view"; page: WorkEmbeddedViewPage; sub: string; query: string };

export function workManagerSub(managerId = "manager", sessionId?: string): string {
  const id = managerId || "manager";
  if (sessionId) {
    return id === "manager"
      ? `manager/session/${encodeURIComponent(sessionId)}`
      : `manager/${encodeURIComponent(id)}/session/${encodeURIComponent(sessionId)}`;
  }
  return id === "manager" ? "manager" : `manager/${encodeURIComponent(id)}`;
}

export function workTaskSub(taskId: string, agentId?: string): string {
  if (agentId) return `task/${encodeURIComponent(taskId)}/agent/${encodeURIComponent(agentId)}`;
  return `task/${encodeURIComponent(taskId)}`;
}

export function workSpecialistSub(specialistId: string, projectId?: string): string {
  const base = `specialist/${encodeURIComponent(specialistId)}`;
  return projectId ? `${base}?project=${encodeURIComponent(projectId)}` : base;
}

export function workProjectSub(projectId: string, tail = ""): string {
  const cleanTail = tail.replace(/^\/+/, "");
  return `project/${encodeURIComponent(projectId)}${cleanTail ? `/${cleanTail}` : ""}`;
}

export function workViewSub(page: WorkEmbeddedViewPage, sub = "", query = ""): string {
  const cleanSub = sub.replace(/^\/+/, "");
  const cleanQuery = query.replace(/^\?/, "");
  const base = `view/${page}${cleanSub ? `/${cleanSub}` : ""}`;
  if (!cleanQuery) return base;
  return `${base}${base.includes("?") ? "&" : "?"}${cleanQuery}`;
}

/** Map an internal hash (#projects/..., #tasks/..., #schedules..., #ledger..., #gates..., #history..., #settings..., #work/...)
 * into the corresponding `#work/...` sub-path so navigation stays inside Work. Returns null for external or non-Work routes. */
export function workSubFromHash(hash: string): string | null {
  if (!hash.startsWith("#")) return null;
  const raw = hash.replace(/^#\/?/, "");
  if (!raw) return null;
  const cut = raw.search(/[/?]/);
  const pagePart = cut >= 0 ? raw.slice(0, cut) : raw;
  const rest = cut >= 0 ? raw.slice(cut) : "";
  const subPart = rest.startsWith("/") ? rest.slice(1) : "";

  if (pagePart === "work") {
    return subPart || "manager";
  }
  if (pagePart === "projects") {
    const clean = subPart.replace(/^\/+/, "");
    return clean ? `project/${clean}` : null;
  }
  if (pagePart === "tasks") {
    if (subPart && !subPart.includes("?") && !subPart.includes("/")) {
      return `task/${subPart}`;
    }
    return `view/tasks${rest}`;
  }
  if (WORK_EMBEDDED_VIEW_PAGES.has(pagePart as WorkEmbeddedViewPage)) {
    return `view/${pagePart}${rest}`;
  }
  return null;
}

/** `#work` is null so the page can restore the stored selection. Any other sub is manager/session, task/agent, project or view. */
export function workSelection(sub: string): WorkSelection | null {
  if (sub === "") return null;
  if (sub === "manager") return { kind: "manager" };
  const directSession = /^manager\/session\/([^?#]+)$/.exec(sub);
  if (directSession) {
    return {
      kind: "manager",
      managerId: "manager",
      sessionId: decodeURIComponent(directSession[1]),
    };
  }
  const managerSession = /^manager\/([^/?#]+)\/session\/([^?#]+)$/.exec(sub);
  if (managerSession) {
    return {
      kind: "manager",
      managerId: decodeURIComponent(managerSession[1]),
      sessionId: decodeURIComponent(managerSession[2]),
    };
  }
  const managerOnly = /^manager\/([^/?#]+)$/.exec(sub);
  if (managerOnly) {
    const managerId = decodeURIComponent(managerOnly[1]);
    return managerId === "manager" ? { kind: "manager" } : { kind: "manager", managerId };
  }
  const taskAgent = /^task\/([^/?#]+)\/agent\/([^/?#]+)$/.exec(sub);
  if (taskAgent) {
    return { kind: "task", taskId: decodeURIComponent(taskAgent[1]), agentId: decodeURIComponent(taskAgent[2]) };
  }
  const match = /^task\/([^/?#]+)$/.exec(sub);
  if (match) {
    return { kind: "task", taskId: decodeURIComponent(match[1]) };
  }
  const specialistMatch = /^specialist\/([^/?#]+)(?:\?(.*))?$/.exec(sub);
  if (specialistMatch) {
    const specialistId = decodeURIComponent(specialistMatch[1]);
    const params = new URLSearchParams(specialistMatch[2] ?? "");
    const projectId = params.get("project") || undefined;
    return { kind: "specialist", specialistId, ...(projectId ? { projectId } : {}) };
  }
  const projectMatch = /^project\/([^/?#]+)(?:\/(.*))?$/.exec(sub);
  if (projectMatch) {
    const projectId = decodeURIComponent(projectMatch[1]);
    const tail = (projectMatch[2] ?? "").replace(/^\/+/, "");
    const projectSub = `${encodeURIComponent(projectId)}${tail ? `/${tail}` : ""}`;
    return { kind: "project", projectId, projectSub };
  }
  const viewMatch = /^view\/([^/?#]+)(.*)$/.exec(sub);
  if (viewMatch && WORK_EMBEDDED_VIEW_PAGES.has(viewMatch[1] as WorkEmbeddedViewPage)) {
    const page = viewMatch[1] as WorkEmbeddedViewPage;
    const rest = viewMatch[2] ?? "";
    const qIndex = rest.indexOf("?");
    const pathPart = qIndex >= 0 ? rest.slice(0, qIndex) : rest;
    const query = qIndex >= 0 ? rest.slice(qIndex + 1) : "";
    const innerSub = pathPart.startsWith("/") ? pathPart.slice(1) : pathPart;
    return { kind: "view", page, sub: innerSub, query };
  }
  return { kind: "manager" };
}

/** Open-list bucket. Ended rows stay in the ended section and are not passed here. */
export function workAttention(task: WorkTask): "needs_you" | "active" | "waiting" | "unstarted" {
  if (task.needs_you || task.waiting_gates > 0 || task.status === "awaiting_budget") return "needs_you";
  if (isUnstartedTask(task.status)) return "unstarted";
  if (task.status === "waiting" || task.status === "pending") return "waiting";
  return "active";
}

/** waiting + pending from the section counts, or null when this response did not give those keys. */
export function waitingTotal(counts: Record<string, number> | null | undefined): number | null {
  if (!counts || (!("waiting" in counts) && !("pending" in counts))) return null;
  return (counts.waiting ?? 0) + (counts.pending ?? 0);
}

/** `total` is needs_you_total. Without it, a later page is not called a total. */
export function needsYouHeading(total: number | null, loaded: number, paging: boolean, locale: Locale = defaultWorkLocale()): string {
  if (locale === "en") {
    if (typeof total === "number") return `Needs your reply · ${total}`;
    return paging ? `Needs your reply · ${loaded} loaded` : "Needs your reply";
  }
  if (typeof total === "number") return `等你回复 · 共 ${total}`;
  return paging ? `等你回复 · 已加载 ${loaded}` : "等你回复";
}

export function waitingHeading(total: number | null, loaded: number, paging: boolean, locale: Locale = defaultWorkLocale()): string {
  if (locale === "en") {
    if (total !== null) return `Waiting · ${total}`;
    return paging ? `Waiting · ${loaded} loaded` : `Waiting · ${loaded}`;
  }
  if (total !== null) return `等待中 · ${total}`;
  return paging ? `等待中 · 已加载 ${loaded}` : `等待中 · ${loaded}`;
}

/**
 * `failingTotal` is the schedules page's failing_total (every failing schedule, all pages).
 * Without it, the loaded pages are not a total: count schedules that have failures, and say so.
 */
export function scheduleSummary(failingTotal: number | null, schedules: WorkSchedule[], paging: boolean, locale: Locale = defaultWorkLocale()): string {
  const running = schedules.some((item) => item.running);
  if (locale === "en") {
    const run = running ? " · running" : "";
    if (typeof failingTotal === "number") return `Schedules · ${failingTotal} failing${run}`;
    const failing = schedules.filter((item) => item.consecutive_failures > 0).length;
    if (failing > 0) return `Schedules · ${failing} failing loaded${run}`;
    if (paging) return `Schedules · loaded${run}`;
    return `Schedules${run}`;
  }
  const run = running ? " · 有任务在跑" : "";
  if (typeof failingTotal === "number") return `定时任务 · 失败共 ${failingTotal}${run}`;
  const failing = schedules.filter((item) => item.consecutive_failures > 0).length;
  if (failing > 0) return `定时任务 · 已加载失败 ${failing}${run}`;
  if (paging) return `定时任务 · 已加载${run}`;
  return `定时任务${run}`;
}

export function taskTitle(title: string | null | undefined, createdAt?: string, taskId?: string, locale: Locale = defaultWorkLocale()): string {
  if (title?.trim() && title !== taskId) return title;
  const when = formatWhen(createdAt ?? null, locale);
  if (locale === "en") {
    return when ? `Untitled task · ${when}` : "Untitled task";
  }
  return when ? `未命名任务 · ${when}` : "未命名任务";
}

export function unavailableCopy(section: "open" | "ended" | "schedules", locale: Locale = defaultWorkLocale()): string {
  if (locale === "en") {
    const name = section === "open" ? "active tasks" : section === "schedules" ? "schedules" : "completed tasks";
    return `This server does not support ${name} yet.`;
  }
  const name = section === "open" ? "进行中任务" : section === "schedules" ? "定时任务" : "已结束任务";
  return `此服务器尚不支持${name}。`;
}

export interface WorkSection<T> {
  items: T[];
  next: string | null;
  /** Status totals for the whole section. Null when this response did not include them. */
  counts: Record<string, number> | null;
  /** needs_you_total from the latest page of this section, or null when the response omitted it. */
  needsYouTotal: number | null;
  /** failing_total from the latest page of this section, or null when the response omitted it. */
  failingTotal: number | null;
  error: string | null;
  missing: boolean;
  loading: boolean;
  ready: boolean;
  retry: () => void;
  loadMore: () => void;
}

export function useWorkSection<T>(
  section: "open" | "ended" | "schedules",
  active: boolean,
  projectId = "",
  status = "",
): WorkSection<T> {
  const [items, setItems] = useState<T[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [counts, setCounts] = useState<Record<string, number> | null>(null);
  const [needsYouTotal, setNeedsYouTotal] = useState<number | null>(null);
  const [failingTotal, setFailingTotal] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  const [loading, setLoading] = useState(active);
  const [ready, setReady] = useState(false);
  const pageCount = useRef(0);
  const storageKey = `${section}:${projectId}:${status}`;
  const [generation, setGeneration] = useState(0);
  const nextRef = useRef<string | null>(null);
  const seq = useRef(0);
  const loadingRef = useRef(false);

  useEffect(() => {
    if (!active) return;
    const ctrl = new AbortController();
    const token = ++seq.current;
    loadingRef.current = true;
    setLoading(true);
    setError(null);
    setMissing(false);
    setReady(false);
    const request = async () => {
      const rows: T[] = [];
      let cursor: string | null = null;
      let latestNeeds: number | null = null;
      let latestFailing: number | null = null;
      const wanted = workStorage.pages(storageKey);
      pageCount.current = 0;
      do {
        const page = await workList({ section,
          ...(section === "ended" ? {} : { limit: 100 }),
          ...(projectId ? { project_id: projectId } : {}),
          ...(status ? { statuses: [status] } : {}),
          ...(cursor ? { cursor } : {}),
        }, ctrl.signal);
        if (token !== seq.current) return;
        rows.push(...((section === "schedules" ? page.schedules : page.items) ?? []) as T[]);
        // The latest page replaces both totals. A page that omits one leaves it null, so a
        // previous response's "共 N" cannot outlive a response that did not give that total.
        latestNeeds = typeof page.needs_you_total === "number" ? page.needs_you_total : null;
        latestFailing = typeof page.failing_total === "number" ? page.failing_total : null;
        if (page.counts) setCounts(page.counts);
        cursor = page.next_cursor;
        pageCount.current++;
      } while (cursor && pageCount.current < wanted);
      if (token !== seq.current) return;
      setNeedsYouTotal(latestNeeds);
      setFailingTotal(latestFailing);
      setItems(rows);
      nextRef.current = cursor;
      setNext(cursor);
      workStorage.setPages(storageKey, pageCount.current);
    };
    request().catch((err: unknown) => {
      if (token !== seq.current || ctrl.signal.aborted) return;
      if (isMissingOperation(err)) { setMissing(true); setItems([]); }
      else setError(errorText(err));
    }).finally(() => {
      if (token !== seq.current || ctrl.signal.aborted) return;
      setLoading(false);
      loadingRef.current = false;
      setReady(true);
    });
    return () => {
      ctrl.abort();
      seq.current += 1;
      loadingRef.current = false;
    };
  }, [active, section, projectId, status, generation, storageKey]);

  function rememberPageTotals(page: WorkListResult) {
    if (page.counts) setCounts(page.counts);
    if (typeof page.needs_you_total === "number") setNeedsYouTotal(page.needs_you_total);
    if (typeof page.failing_total === "number") setFailingTotal(page.failing_total);
  }

  const loadMore = useCallback(() => {
    if (!nextRef.current || loadingRef.current) return;
    const ctrl = new AbortController();
    const token = ++seq.current;
    const cursor = nextRef.current;
    loadingRef.current = true;
    setLoading(true);
    setError(null);
    workList({
      section,
      cursor,
      ...(section === "ended" ? {} : { limit: 100 }),
      ...(section === "ended" && projectId ? { project_id: projectId } : {}),
      ...(section === "ended" && status ? { statuses: [status] } : {}),
    }, ctrl.signal).then((page) => {
      if (token !== seq.current) return;
      const rows = (section === "schedules" ? page.schedules : page.items) ?? [];
      setItems((prev) => [...prev, ...(rows as T[])]);
      rememberPageTotals(page);
      workStorage.setPages(storageKey, ++pageCount.current);
      nextRef.current = page.next_cursor;
      setNext(page.next_cursor);
      setLoading(false);
      loadingRef.current = false;
    }).catch((err: unknown) => {
      if (token !== seq.current || ctrl.signal.aborted) return;
      setLoading(false);
      loadingRef.current = false;
      if (!isMissingOperation(err)) setError(errorText(err));
    });
  }, [section, projectId, status, storageKey]);

  const retry = useCallback(() => setGeneration((n) => n + 1), []);
  return { items, next, counts, needsYouTotal, failingTotal, error, missing, loading, ready, retry, loadMore };
}
