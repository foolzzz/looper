import type { IpcMain, WebContents } from "electron";
import { validateLoopbackPreviewUrl } from "../core/embedded-browser-manager";
import { type ServerAuthParams, directHttpRequest } from "../core/local-auth";
import type { WorkbenchPaneId } from "../core/shortcut-manager";

export type TaskInspectorTab = "workers" | "trace" | "collab";
export type DashboardViewMode = "board" | "list";

export interface WorkbenchOpenDashboardInput {
  view?: DashboardViewMode | null;
  filter?: string | null;
  projectId?: string | null;
  botId?: string | null;
  search?: string | null;
  toggle?: boolean;
}

export interface WorkbenchOpenTaskDetailInput {
  taskId: string;
  pane?: WorkbenchPaneId | null;
  inspector?: TaskInspectorTab | null;
  worktreeKey?: string | null;
  dispatchId?: string | null;
  filePath?: string | null;
}

export type ParsedLooperDeepLink =
  | {
      kind: "dashboard";
      view: DashboardViewMode | null;
      filter: string | null;
      projectId: string | null;
      botId: string | null;
      search: string | null;
      routeHash: string;
    }
  | {
      kind: "task";
      taskId: string;
      pane: WorkbenchPaneId | null;
      inspector: TaskInspectorTab | null;
      routeHash: string;
    };

export interface RemotePortForwardStartInput {
  hostId: string;
  remotePort: number;
  taskId?: string | null;
  worktreeKey?: string | null;
  remoteHostLabel?: string | null;
}

export interface RemotePortForwardInfo {
  forwardId: string;
  hostId: string;
  remotePort: number;
  localPort: number | null;
  localUrl: string;
  taskId?: string | null;
  worktreeKey?: string | null;
  healthy?: boolean;
}

export interface RemotePortForwardStartResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  forward?: RemotePortForwardInfo;
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface RemotePortForwardStopInput {
  forwardId: string;
}

export interface RemotePortForwardStopResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  forwardId: string;
  stopped: boolean;
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface RemotePortForwardListInput {
  hostId?: string | null;
  taskId?: string | null;
  worktreeKey?: string | null;
}

export interface RemotePortForwardListResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  forwards: RemotePortForwardInfo[];
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface WorktreeDiffFileSummary {
  path: string;
  oldPath: string | null;
  status: string;
  staged: boolean;
  additions: number;
  deletions: number;
  binary: boolean;
  truncated: boolean;
  openCommentCount: number;
}

export interface WorktreeDiffSummaryInput {
  worktreeKey: string;
  baseRef?: string | null;
  includeUntracked?: boolean;
  limit?: number;
}

export interface WorktreeDiffSummaryResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  worktreeKey: string;
  branch: string | null;
  baseRef: string | null;
  headSha: string | null;
  fileCount: number;
  openCommentCount: number;
  totalAdditions: number;
  totalDeletions: number;
  truncated: boolean;
  files: WorktreeDiffFileSummary[];
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface WorkbenchQuickSteerInput {
  taskId?: string | null;
  dispatchId?: string | null;
  to?: string | null;
  body: string;
  delivery?: "steer" | "queue";
}

export interface WorkbenchQuickSteerResult {
  ok: boolean;
  supported: boolean;
  deliveryMode: "steer" | "queued" | string;
  fallbackReason: string | null;
  interruptStatus: string | null;
  matchedDispatches: string[];
  messageId: number | null;
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface WorkbenchJumpToDiffInput {
  worktreeKey: string;
  dispatchId?: string | null;
  filePath?: string | null;
  routeHash?: string | null;
}

export interface WorkbenchFocusPaneInput {
  pane: WorkbenchPaneId;
  toggle?: boolean;
}

interface RawEnvelopeError {
  code?: unknown;
  message?: unknown;
  reason?: unknown;
  details?: Record<string, unknown>;
}

interface ParsedEnvelope {
  status?: unknown;
  result?: Record<string, unknown>;
  error?: RawEnvelopeError;
}

function buildHeaders(auth: ServerAuthParams): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (auth.bearerToken && auth.bearerToken.trim()) {
    headers.Authorization = `Bearer ${auth.bearerToken.trim()}`;
  } else if (auth.cookieHeader && auth.cookieHeader.trim()) {
    headers.Cookie = auth.cookieHeader.trim();
  }
  return headers;
}

function asRecord(val: unknown): Record<string, unknown> {
  return val && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : {};
}

function asString(val: unknown, fallback = ""): string {
  return typeof val === "string" ? val.trim() : fallback;
}

function asNullableString(val: unknown): string | null {
  if (typeof val !== "string") return null;
  const trimmed = val.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function asNonNegativeInt(val: unknown, fallback = 0): number {
  return typeof val === "number" && Number.isFinite(val) && val >= 0
    ? Math.floor(val)
    : fallback;
}

function parseEnvelope(rawBody: string): ParsedEnvelope | null {
  if (!rawBody || !rawBody.trim()) return null;
  try {
    const parsed = JSON.parse(rawBody) as unknown;
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as ParsedEnvelope;
    }
    return null;
  } catch {
    return null;
  }
}

function extractErrorInfo(
  statusCode: number,
  envelope: ParsedEnvelope | null,
  rawBody: string,
): { code: string; reason: string; message: string; isUnsupported: boolean; isDisabled: boolean } {
  const errObj = asRecord(envelope?.error);
  const details = asRecord(errObj.details);
  const code = asString(errObj.code);
  const reason = asString(errObj.reason) || asString(details.reason);
  const message =
    asString(errObj.message) || (rawBody ? rawBody.slice(0, 180) : `HTTP ${statusCode}`);
  const isUnsupported = statusCode === 404 || statusCode === 405 || statusCode === 501;
  const isDisabled =
    statusCode === 403 &&
    (reason === "feature_disabled" ||
      code === "FEATURE_DISABLED" ||
      message.toLowerCase().includes("feature_disabled") ||
      message.toLowerCase().includes("disabled"));
  return { code, reason, message, isUnsupported, isDisabled };
}

function parseDiffFileSummary(raw: unknown): WorktreeDiffFileSummary | null {
  const r = asRecord(raw);
  const filePath = asString(r.path);
  if (!filePath) return null;
  return {
    path: filePath,
    oldPath: asNullableString(r.old_path),
    status: asString(r.status) || "M",
    staged: r.staged === true,
    additions: asNonNegativeInt(r.additions),
    deletions: asNonNegativeInt(r.deletions),
    binary: r.binary === true,
    truncated: r.truncated === true,
    openCommentCount: asNonNegativeInt(r.open_comment_count),
  };
}

function emptyDiffSummary(
  worktreeKey: string,
  opts: {
    ok: boolean;
    supported: boolean;
    enabled: boolean;
    error?: string;
    errorCode?: string;
    reason?: string;
  },
): WorktreeDiffSummaryResult {
  return {
    ok: opts.ok,
    supported: opts.supported,
    enabled: opts.enabled,
    worktreeKey,
    branch: null,
    baseRef: null,
    headSha: null,
    fileCount: 0,
    openCommentCount: 0,
    totalAdditions: 0,
    totalDeletions: 0,
    truncated: false,
    files: [],
    ...(opts.error ? { error: opts.error } : {}),
    ...(opts.errorCode ? { errorCode: opts.errorCode } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
  };
}

/**
 * Fetches worktree changed-file summary from `POST /api/v1/worktree_diff/files`.
 * Gracefully fails closed when `workbench.worktree_diff.enabled` is `false`
 * (HTTP 403 `feature_disabled`) or when talking to an older server (404/405/501).
 */
export async function fetchWorktreeDiffSummary(
  auth: ServerAuthParams,
  input: WorktreeDiffSummaryInput,
): Promise<WorktreeDiffSummaryResult> {
  const worktreeKey = asString(input?.worktreeKey);
  if (!worktreeKey) {
    return emptyDiffSummary("", {
      ok: false,
      supported: true,
      enabled: true,
      error: "worktreeKey is required",
      errorCode: "INVALID",
    });
  }

  try {
    const origin = new URL(auth.baseUrl).origin;
    const payload: Record<string, unknown> = { worktree_key: worktreeKey };
    if (input.baseRef && input.baseRef.trim()) {
      payload.base_ref = input.baseRef.trim();
    }
    if (typeof input.includeUntracked === "boolean") {
      payload.include_untracked = input.includeUntracked;
    }
    if (typeof input.limit === "number" && Number.isFinite(input.limit) && input.limit > 0) {
      payload.limit = Math.min(500, Math.max(1, Math.floor(input.limit)));
    }

    const res = await directHttpRequest({
      url: `${origin}/api/v1/worktree_diff/files`,
      method: "POST",
      headers: buildHeaders(auth),
      body: JSON.stringify(payload),
      timeoutMs: auth.timeoutMs ?? 5_000,
      pinnedSha256: auth.pinnedSha256,
    });

    const envelope = parseEnvelope(res.body);
    if (res.statusCode >= 200 && res.statusCode < 300 && envelope?.status === "ok") {
      const result = asRecord(envelope.result);
      const rawFiles = Array.isArray(result.files) ? result.files : [];
      const files = rawFiles
        .map(parseDiffFileSummary)
        .filter((f): f is WorktreeDiffFileSummary => f !== null);
      const openCommentCount = files.reduce((acc, f) => acc + f.openCommentCount, 0);
      return {
        ok: true,
        supported: true,
        enabled: true,
        worktreeKey: asString(result.worktree_key) || worktreeKey,
        branch: asNullableString(result.branch),
        baseRef: asNullableString(result.base_ref),
        headSha: asNullableString(result.head_sha),
        fileCount: files.length,
        openCommentCount,
        totalAdditions: asNonNegativeInt(
          result.total_additions,
          files.reduce((acc, f) => acc + f.additions, 0),
        ),
        totalDeletions: asNonNegativeInt(
          result.total_deletions,
          files.reduce((acc, f) => acc + f.deletions, 0),
        ),
        truncated: result.truncated === true,
        files,
      };
    }

    const info = extractErrorInfo(res.statusCode, envelope, res.body);
    if (info.isDisabled) {
      return emptyDiffSummary(worktreeKey, {
        ok: true,
        supported: true,
        enabled: false,
        reason: info.reason || "feature_disabled",
      });
    }
    if (info.isUnsupported) {
      return emptyDiffSummary(worktreeKey, {
        ok: true,
        supported: false,
        enabled: false,
      });
    }
    return emptyDiffSummary(worktreeKey, {
      ok: false,
      supported: true,
      enabled: true,
      error: info.message,
      ...(info.code ? { errorCode: info.code } : {}),
      ...(info.reason ? { reason: info.reason } : {}),
    });
  } catch (err) {
    return emptyDiffSummary(worktreeKey, {
      ok: false,
      supported: false,
      enabled: false,
      error: err instanceof Error ? err.message : String(err),
    });
  }
}

/**
 * Sends a quick Mid-Turn Steer (or queued) message to an active live worker
 * via `POST /api/v1/live_workers/send`.
 */
export async function sendWorkbenchQuickSteer(
  auth: ServerAuthParams,
  input: WorkbenchQuickSteerInput,
): Promise<WorkbenchQuickSteerResult> {
  const targetTo = asString(input?.to) || asString(input?.dispatchId);
  const body = asString(input?.body);
  const taskId = asString(input?.taskId) || "*";
  const delivery: "steer" | "queue" = input?.delivery === "queue" ? "queue" : "steer";

  if (!targetTo) {
    return {
      ok: false,
      supported: true,
      deliveryMode: delivery,
      fallbackReason: null,
      interruptStatus: null,
      matchedDispatches: [],
      messageId: null,
      error: "Target worker dispatchId or seat is required",
      errorCode: "INVALID",
    };
  }
  if (!body) {
    return {
      ok: false,
      supported: true,
      deliveryMode: delivery,
      fallbackReason: null,
      interruptStatus: null,
      matchedDispatches: [],
      messageId: null,
      error: "Steer message body must not be empty",
      errorCode: "INVALID",
    };
  }

  try {
    const origin = new URL(auth.baseUrl).origin;
    const res = await directHttpRequest({
      url: `${origin}/api/v1/live_workers/send`,
      method: "POST",
      headers: buildHeaders(auth),
      body: JSON.stringify({
        task_id: taskId,
        to: targetTo,
        body,
        delivery,
        interrupt: false,
      }),
      timeoutMs: auth.timeoutMs ?? 8_000,
      pinnedSha256: auth.pinnedSha256,
    });

    const envelope = parseEnvelope(res.body);
    if (res.statusCode >= 200 && res.statusCode < 300 && envelope?.status === "ok") {
      const result = asRecord(envelope.result);
      const rawDelivery = asString(result.delivery_mode);
      const interruptStatus = asNullableString(result.interrupt_status);
      const resolvedDelivery =
        rawDelivery ||
        (interruptStatus === "queued_after_turn" ? "queued" : delivery === "queue" ? "queued" : "steer");
      const matchedDispatches = Array.isArray(result.matched_dispatches)
        ? result.matched_dispatches.filter((id): id is string => typeof id === "string")
        : [];
      const messageId =
        typeof result.message_id === "number" && Number.isFinite(result.message_id)
          ? Math.floor(result.message_id)
          : null;
      return {
        ok: true,
        supported: true,
        deliveryMode: resolvedDelivery,
        fallbackReason: asNullableString(result.fallback_reason),
        interruptStatus,
        matchedDispatches,
        messageId,
      };
    }

    const info = extractErrorInfo(res.statusCode, envelope, res.body);
    return {
      ok: false,
      supported: !info.isUnsupported,
      deliveryMode: delivery,
      fallbackReason: null,
      interruptStatus: null,
      matchedDispatches: [],
      messageId: null,
      error: info.message,
      ...(info.code ? { errorCode: info.code } : {}),
      ...(info.reason ? { reason: info.reason } : {}),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      deliveryMode: delivery,
      fallbackReason: null,
      interruptStatus: null,
      matchedDispatches: [],
      messageId: null,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export interface RegisterWorkbenchIpcDeps {
  ipcMain: Pick<IpcMain, "handle">;
  isTrustedShellSender: (sender: WebContents) => boolean;
  getActiveServerAuthParams: () => Promise<ServerAuthParams>;
  onOpenCommandPalette: () => void;
  onFocusPane: (payload: WorkbenchFocusPaneInput) => void;
  onJumpToWorktreeDiff: (payload: WorkbenchJumpToDiffInput) => void;
  onOpenDashboard?: (payload: WorkbenchOpenDashboardInput) => void;
  onOpenTaskDetail?: (payload: WorkbenchOpenTaskDetailInput) => void;
}

const VALID_PANES = new Set<WorkbenchPaneId>(["chat", "diff", "terminal", "browser"]);
const VALID_INSPECTOR_TABS = new Set<TaskInspectorTab>(["workers", "trace", "collab"]);
const VALID_DASHBOARD_VIEWS = new Set<DashboardViewMode>(["board", "list"]);

export function buildDashboardRouteHash(input?: WorkbenchOpenDashboardInput | null): string {
  const params = new URLSearchParams();
  if (input?.view && VALID_DASHBOARD_VIEWS.has(input.view)) {
    params.set("view", input.view);
  }
  const filter = asNullableString(input?.filter);
  if (filter) params.set("filter", filter);
  const projectId = asNullableString(input?.projectId);
  if (projectId) params.set("project", projectId);
  const botId = asNullableString(input?.botId);
  if (botId) params.set("bot", botId);
  const search = asNullableString(input?.search);
  if (search) params.set("search", search);
  const qs = params.toString();
  return qs ? `#tasks?${qs}` : "#tasks";
}

export function buildTaskDetailRouteHash(input: WorkbenchOpenTaskDetailInput): string {
  const taskId = asString(input?.taskId);
  if (!taskId) return "#tasks";
  const params = new URLSearchParams();
  if (input.pane && VALID_PANES.has(input.pane)) {
    params.set("pane", input.pane);
  }
  if (input.inspector && VALID_INSPECTOR_TABS.has(input.inspector)) {
    params.set("inspector", input.inspector);
  }
  const filePath = asNullableString(input.filePath);
  if (filePath) params.set("file", filePath);
  const dispatchId = asNullableString(input.dispatchId);
  if (dispatchId) params.set("dispatch", dispatchId);
  const qs = params.toString();
  const base = `#tasks/${encodeURIComponent(taskId)}`;
  return qs ? `${base}?${qs}` : base;
}

/**
 * Parses `looper://dashboard?...` and `looper://task/<taskId>?pane=...&inspector=...`
 * deep-links. Returns `null` for pairing URIs (`looper://pair`) or unsupported schemes/routes.
 */
export function parseLooperDeepLink(rawUri: string): ParsedLooperDeepLink | null {
  const trimmed = asString(rawUri);
  if (!trimmed || !trimmed.toLowerCase().startsWith("looper://")) {
    return null;
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol.toLowerCase() !== "looper:") {
    return null;
  }
  const host = parsed.hostname.toLowerCase();
  if (host === "dashboard" || host === "tasks") {
    const rawView = asString(parsed.searchParams.get("view")).toLowerCase();
    const view: DashboardViewMode | null = VALID_DASHBOARD_VIEWS.has(rawView as DashboardViewMode)
      ? (rawView as DashboardViewMode)
      : null;
    const filter = asNullableString(parsed.searchParams.get("filter"));
    const projectId = asNullableString(parsed.searchParams.get("project"));
    const botId = asNullableString(parsed.searchParams.get("bot"));
    const search = asNullableString(parsed.searchParams.get("search"));
    const routeHash = buildDashboardRouteHash({ view, filter, projectId, botId, search });
    return {
      kind: "dashboard",
      view,
      filter,
      projectId,
      botId,
      search,
      routeHash,
    };
  }

  if (host === "task") {
    const segments = parsed.pathname
      .split("/")
      .map((s) => s.trim())
      .filter(Boolean);
    if (segments.length !== 1) return null;
    let taskId: string;
    try {
      taskId = decodeURIComponent(segments[0]).trim();
    } catch {
      return null;
    }
    if (!taskId || taskId === "." || taskId === ".." || taskId.includes("/") || taskId.includes("\\")) {
      return null;
    }
    const rawPane = asString(parsed.searchParams.get("pane")).toLowerCase();
    const pane: WorkbenchPaneId | null = VALID_PANES.has(rawPane as WorkbenchPaneId)
      ? (rawPane as WorkbenchPaneId)
      : null;
    const rawInspector = asString(parsed.searchParams.get("inspector")).toLowerCase();
    const inspector: TaskInspectorTab | null = VALID_INSPECTOR_TABS.has(
      rawInspector as TaskInspectorTab,
    )
      ? (rawInspector as TaskInspectorTab)
      : null;
    const routeHash = buildTaskDetailRouteHash({ taskId, pane, inspector });
    return {
      kind: "task",
      taskId,
      pane,
      inspector,
      routeHash,
    };
  }

  return null;
}

function parseRemotePortForwardRecord(raw: unknown): RemotePortForwardInfo | null {
  const r = asRecord(raw);
  const forwardId = asString(r.forward_id);
  const hostId = asString(r.host_id);
  const localUrl = asString(r.local_url);
  const remotePort =
    typeof r.remote_port === "number" && Number.isInteger(r.remote_port) ? r.remote_port : 0;
  if (!forwardId || !hostId || !localUrl || remotePort < 1024 || remotePort > 65535) {
    return null;
  }
  const loopback = validateLoopbackPreviewUrl(localUrl);
  if (!loopback.ok) {
    return null;
  }
  return {
    forwardId,
    hostId,
    remotePort,
    localPort:
      typeof r.local_port === "number" && Number.isInteger(r.local_port)
        ? r.local_port
        : loopback.port,
    localUrl: loopback.url,
    taskId: asNullableString(r.task_id),
    worktreeKey: asNullableString(r.worktree_key),
    ...(typeof r.healthy === "boolean" ? { healthy: r.healthy } : {}),
  };
}

/**
 * Requests an SSH local loopback port forward (`127.0.0.1:<local_port> -> 127.0.0.1:<remote_port>`)
 * via Track A's frozen `POST /api/v1/remote_worktree/port_forward_start`.
 * Strictly fails closed if the feature is disabled, unsupported, invalid port, or if the
 * server returns a non-loopback URL.
 */
export async function startRemotePortForward(
  auth: ServerAuthParams,
  input: RemotePortForwardStartInput,
): Promise<RemotePortForwardStartResult> {
  const hostId = asString(input?.hostId);
  const remotePort = input?.remotePort;
  if (!hostId) {
    return {
      ok: false,
      supported: true,
      enabled: true,
      error: "hostId is required",
      errorCode: "INVALID",
    };
  }
  if (!Number.isInteger(remotePort) || remotePort < 1024 || remotePort > 65535) {
    return {
      ok: false,
      supported: true,
      enabled: true,
      error: "remotePort must be an integer between 1024 and 65535",
      errorCode: "INVALID",
    };
  }

  try {
    const origin = new URL(auth.baseUrl).origin;
    const payload: Record<string, unknown> = {
      host_id: hostId,
      remote_port: remotePort,
    };
    const taskId = asNullableString(input.taskId);
    if (taskId) payload.task_id = taskId;
    const worktreeKey = asNullableString(input.worktreeKey);
    if (worktreeKey) payload.worktree_key = worktreeKey;

    const res = await directHttpRequest({
      url: `${origin}/api/v1/remote_worktree/port_forward_start`,
      method: "POST",
      headers: buildHeaders(auth),
      body: JSON.stringify(payload),
      timeoutMs: auth.timeoutMs ?? 12_000,
      pinnedSha256: auth.pinnedSha256,
    });

    const envelope = parseEnvelope(res.body);
    if (res.statusCode >= 200 && res.statusCode < 300 && envelope?.status === "ok") {
      const result = asRecord(envelope.result);
      const localUrl = asString(result.local_url);
      const loopback = validateLoopbackPreviewUrl(localUrl);
      if (!loopback.ok) {
        return {
          ok: false,
          supported: true,
          enabled: true,
          error: loopback.error,
          errorCode: "INVALID_LOOPBACK_URL",
        };
      }
      const forward = parseRemotePortForwardRecord({
        ...result,
        host_id: asString(result.host_id) || hostId,
        remote_port:
          typeof result.remote_port === "number" && Number.isInteger(result.remote_port)
            ? result.remote_port
            : remotePort,
      });
      if (!forward) {
        return {
          ok: false,
          supported: true,
          enabled: true,
          error: "Server returned incomplete port forward descriptor",
          errorCode: "INVALID_RESPONSE",
        };
      }
      return {
        ok: true,
        supported: true,
        enabled: true,
        forward,
      };
    }

    const info = extractErrorInfo(res.statusCode, envelope, res.body);
    if (info.isDisabled) {
      return {
        ok: false,
        supported: true,
        enabled: false,
        error: info.message,
        errorCode: info.code || "FORBIDDEN",
        reason: info.reason || "feature_disabled",
      };
    }
    if (info.isUnsupported) {
      return {
        ok: false,
        supported: false,
        enabled: false,
        error: info.message,
        errorCode: info.code || "UNSUPPORTED",
      };
    }
    return {
      ok: false,
      supported: true,
      enabled: true,
      error: info.message,
      ...(info.code ? { errorCode: info.code } : {}),
      ...(info.reason ? { reason: info.reason } : {}),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

const inFlightRemoteForwardStops = new Map<string, Promise<RemotePortForwardStopResult>>();

/**
 * Stops an active SSH port forward via `POST /api/v1/remote_worktree/port_forward_stop`.
 * Concurrent stop requests for the same origin and forwardId share one in-flight request.
 */
export async function stopRemotePortForward(
  auth: ServerAuthParams,
  input: RemotePortForwardStopInput,
): Promise<RemotePortForwardStopResult> {
  const forwardId = asString(input?.forwardId);
  if (!forwardId) {
    return {
      ok: false,
      supported: true,
      enabled: true,
      forwardId: "",
      stopped: false,
      error: "forwardId is required",
      errorCode: "INVALID",
    };
  }

  let origin: string;
  try {
    origin = new URL(auth.baseUrl).origin;
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      forwardId,
      stopped: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }

  const dedupeKey = `${origin}::${forwardId}`;
  const existing = inFlightRemoteForwardStops.get(dedupeKey);
  if (existing) {
    return existing;
  }

  const stopPromise = (async (): Promise<RemotePortForwardStopResult> => {
    try {
      const res = await directHttpRequest({
        url: `${origin}/api/v1/remote_worktree/port_forward_stop`,
        method: "POST",
        headers: buildHeaders(auth),
        body: JSON.stringify({ forward_id: forwardId }),
        timeoutMs: auth.timeoutMs ?? 8_000,
        pinnedSha256: auth.pinnedSha256,
      });

      const envelope = parseEnvelope(res.body);
      if (res.statusCode >= 200 && res.statusCode < 300 && envelope?.status === "ok") {
        const result = asRecord(envelope.result);
        return {
          ok: true,
          supported: true,
          enabled: true,
          forwardId: asString(result.forward_id) || forwardId,
          stopped: result.stopped !== false,
        };
      }

      const info = extractErrorInfo(res.statusCode, envelope, res.body);
      return {
        ok: false,
        supported: !info.isUnsupported,
        enabled: !info.isDisabled && !info.isUnsupported,
        forwardId,
        stopped: false,
        error: info.message,
        ...(info.code ? { errorCode: info.code } : {}),
        ...(info.reason ? { reason: info.reason } : {}),
      };
    } catch (err) {
      return {
        ok: false,
        supported: false,
        enabled: false,
        forwardId,
        stopped: false,
        error: err instanceof Error ? err.message : String(err),
      };
    }
  })();

  inFlightRemoteForwardStops.set(dedupeKey, stopPromise);
  try {
    return await stopPromise;
  } finally {
    if (inFlightRemoteForwardStops.get(dedupeKey) === stopPromise) {
      inFlightRemoteForwardStops.delete(dedupeKey);
    }
  }
}

/**
 * Lists active SSH port forwards via `POST /api/v1/remote_worktree/port_forward_list`.
 */
export async function listRemotePortForwards(
  auth: ServerAuthParams,
  input?: RemotePortForwardListInput,
): Promise<RemotePortForwardListResult> {
  try {
    const origin = new URL(auth.baseUrl).origin;
    const payload: Record<string, unknown> = {};
    const hostId = asNullableString(input?.hostId);
    if (hostId) payload.host_id = hostId;
    const taskId = asNullableString(input?.taskId);
    if (taskId) payload.task_id = taskId;
    const worktreeKey = asNullableString(input?.worktreeKey);
    if (worktreeKey) payload.worktree_key = worktreeKey;

    const res = await directHttpRequest({
      url: `${origin}/api/v1/remote_worktree/port_forward_list`,
      method: "POST",
      headers: buildHeaders(auth),
      body: JSON.stringify(payload),
      timeoutMs: auth.timeoutMs ?? 6_000,
      pinnedSha256: auth.pinnedSha256,
    });

    const envelope = parseEnvelope(res.body);
    if (res.statusCode >= 200 && res.statusCode < 300 && envelope?.status === "ok") {
      const result = asRecord(envelope.result);
      const rawList = Array.isArray(result.forwards)
        ? result.forwards
        : Array.isArray(result.items)
          ? result.items
          : [];
      const forwards = rawList
        .map(parseRemotePortForwardRecord)
        .filter((f): f is RemotePortForwardInfo => f !== null);
      return {
        ok: true,
        supported: true,
        enabled: true,
        forwards,
      };
    }

    const info = extractErrorInfo(res.statusCode, envelope, res.body);
    if (info.isDisabled) {
      return {
        ok: true,
        supported: true,
        enabled: false,
        forwards: [],
        reason: info.reason || "feature_disabled",
      };
    }
    if (info.isUnsupported) {
      return {
        ok: true,
        supported: false,
        enabled: false,
        forwards: [],
      };
    }
    return {
      ok: false,
      supported: true,
      enabled: true,
      forwards: [],
      error: info.message,
      ...(info.code ? { errorCode: info.code } : {}),
      ...(info.reason ? { reason: info.reason } : {}),
    };
  } catch (err) {
    return {
      ok: false,
      supported: false,
      enabled: false,
      forwards: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export function registerWorkbenchIpc(deps: RegisterWorkbenchIpcDeps): void {
  const {
    ipcMain,
    isTrustedShellSender,
    getActiveServerAuthParams,
    onOpenCommandPalette,
    onFocusPane,
    onJumpToWorktreeDiff,
    onOpenDashboard,
    onOpenTaskDetail,
  } = deps;

  const assertTrusted = (sender: WebContents, channel: string) => {
    if (!isTrustedShellSender(sender)) {
      throw new Error(`Unauthorized sender for ${channel}`);
    }
  };

  ipcMain.handle(
    "workbench:worktree-diff-summary",
    async (event, input: WorktreeDiffSummaryInput): Promise<WorktreeDiffSummaryResult> => {
      assertTrusted(event.sender, "workbench:worktree-diff-summary");
      try {
        const auth = await getActiveServerAuthParams();
        return await fetchWorktreeDiffSummary(auth, input ?? { worktreeKey: "" });
      } catch (err) {
        return emptyDiffSummary(asString(input?.worktreeKey), {
          ok: false,
          supported: false,
          enabled: false,
          error: err instanceof Error ? err.message : String(err),
        });
      }
    },
  );

  ipcMain.handle(
    "workbench:quick-steer",
    async (event, input: WorkbenchQuickSteerInput): Promise<WorkbenchQuickSteerResult> => {
      assertTrusted(event.sender, "workbench:quick-steer");
      try {
        const auth = await getActiveServerAuthParams();
        return await sendWorkbenchQuickSteer(auth, input ?? { body: "" });
      } catch (err) {
        return {
          ok: false,
          supported: false,
          deliveryMode: "steer",
          fallbackReason: null,
          interruptStatus: null,
          matchedDispatches: [],
          messageId: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "workbench:jump-to-diff",
    (event, input: WorkbenchJumpToDiffInput): { ok: boolean; error?: string } => {
      assertTrusted(event.sender, "workbench:jump-to-diff");
      const worktreeKey = asString(input?.worktreeKey);
      if (!worktreeKey) {
        return { ok: false, error: "worktreeKey is required" };
      }
      onJumpToWorktreeDiff({
        worktreeKey,
        dispatchId: asNullableString(input?.dispatchId),
        filePath: asNullableString(input?.filePath),
        routeHash: asNullableString(input?.routeHash),
      });
      return { ok: true };
    },
  );

  ipcMain.handle("workbench:open-command-palette", (event): { ok: boolean } => {
    assertTrusted(event.sender, "workbench:open-command-palette");
    onOpenCommandPalette();
    return { ok: true };
  });

  ipcMain.handle(
    "workbench:focus-pane",
    (event, input: WorkbenchFocusPaneInput): { ok: boolean; error?: string } => {
      assertTrusted(event.sender, "workbench:focus-pane");
      if (!input || !VALID_PANES.has(input.pane)) {
        return { ok: false, error: "Invalid workbench pane" };
      }
      onFocusPane({ pane: input.pane, toggle: Boolean(input.toggle) });
      return { ok: true };
    },
  );

  ipcMain.handle(
    "workbench:open-dashboard",
    (event, input?: WorkbenchOpenDashboardInput): { ok: boolean; routeHash: string } => {
      assertTrusted(event.sender, "workbench:open-dashboard");
      const rawView = asString(input?.view).toLowerCase();
      const view: DashboardViewMode | null = VALID_DASHBOARD_VIEWS.has(rawView as DashboardViewMode)
        ? (rawView as DashboardViewMode)
        : null;
      const normalized: WorkbenchOpenDashboardInput = {
        view,
        filter: asNullableString(input?.filter),
        projectId: asNullableString(input?.projectId),
        botId: asNullableString(input?.botId),
        search: asNullableString(input?.search),
        toggle: Boolean(input?.toggle),
      };
      const routeHash = buildDashboardRouteHash(normalized);
      onOpenDashboard?.(normalized);
      return { ok: true, routeHash };
    },
  );

  ipcMain.handle(
    "workbench:open-task-detail",
    (event, input: WorkbenchOpenTaskDetailInput): { ok: boolean; routeHash?: string; error?: string } => {
      assertTrusted(event.sender, "workbench:open-task-detail");
      const taskId = asString(input?.taskId);
      if (!taskId) {
        return { ok: false, error: "taskId is required" };
      }
      const rawPane = asString(input?.pane).toLowerCase();
      const pane: WorkbenchPaneId | null = VALID_PANES.has(rawPane as WorkbenchPaneId)
        ? (rawPane as WorkbenchPaneId)
        : null;
      const rawInspector = asString(input?.inspector).toLowerCase();
      const inspector: TaskInspectorTab | null = VALID_INSPECTOR_TABS.has(
        rawInspector as TaskInspectorTab,
      )
        ? (rawInspector as TaskInspectorTab)
        : null;
      const normalized: WorkbenchOpenTaskDetailInput = {
        taskId,
        pane,
        inspector,
        worktreeKey: asNullableString(input?.worktreeKey),
        dispatchId: asNullableString(input?.dispatchId),
        filePath: asNullableString(input?.filePath),
      };
      const routeHash = buildTaskDetailRouteHash(normalized);
      onOpenTaskDetail?.(normalized);
      return { ok: true, routeHash };
    },
  );

  ipcMain.handle(
    "workbench:remote-port-forward-start",
    async (
      event,
      input: RemotePortForwardStartInput,
    ): Promise<RemotePortForwardStartResult> => {
      assertTrusted(event.sender, "workbench:remote-port-forward-start");
      try {
        const auth = await getActiveServerAuthParams();
        return await startRemotePortForward(auth, input ?? { hostId: "", remotePort: 0 });
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "workbench:remote-port-forward-stop",
    async (
      event,
      input: RemotePortForwardStopInput,
    ): Promise<RemotePortForwardStopResult> => {
      assertTrusted(event.sender, "workbench:remote-port-forward-stop");
      try {
        const auth = await getActiveServerAuthParams();
        return await stopRemotePortForward(auth, input ?? { forwardId: "" });
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          forwardId: asString(input?.forwardId),
          stopped: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "workbench:remote-port-forward-list",
    async (
      event,
      input?: RemotePortForwardListInput,
    ): Promise<RemotePortForwardListResult> => {
      assertTrusted(event.sender, "workbench:remote-port-forward-list");
      try {
        const auth = await getActiveServerAuthParams();
        return await listRemotePortForwards(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          forwards: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
}
