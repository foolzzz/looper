import type { IpcMain, WebContents } from "electron";
import { type ServerAuthParams, directHttpRequest } from "../core/local-auth";
import type { WorkbenchPaneId } from "../core/shortcut-manager";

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
}

const VALID_PANES = new Set<WorkbenchPaneId>(["chat", "diff", "terminal", "browser"]);

export function registerWorkbenchIpc(deps: RegisterWorkbenchIpcDeps): void {
  const {
    ipcMain,
    isTrustedShellSender,
    getActiveServerAuthParams,
    onOpenCommandPalette,
    onFocusPane,
    onJumpToWorktreeDiff,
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
}
