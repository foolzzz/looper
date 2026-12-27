import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export type AutomationKind = "cron" | "event" | "watch_pr" | "once";

export type AutomationEventSource = "webhook" | "entity_watch" | "internal_bus" | "work_item";

export type AutomationRunStatus =
  | "running"
  | "succeeded"
  | "failed"
  | "skipped_precheck"
  | "folded"
  | "circuit_broken"
  | "expired"
  | string;

export interface AutomationDefinition {
  automationId: string;
  name: string;
  kind: AutomationKind;
  enabled: boolean;
  managerId: string;
  projectId: string | null;
  cron: string | null;
  timezone: string;
  eventSource: AutomationEventSource | null;
  eventFilter: Record<string, unknown>;
  precheckCommand: string | null;
  precheckTimeoutSec: number;
  precheckWorkDir: string;
  subjectKeyTemplate: string;
  once: boolean;
  deadlineAt: string | null;
  firedOnceAt: string | null;
  targetSessionKey: string | null;
  originDispatchId: string | null;
  workItemId: string | null;
  promptTemplate: string;
  entityRef: string | null;
  maxFixAttempts: number;
  fixAttemptsUsed: number;
  whoCanAsk: string[];
  ownerGate: boolean;
  nextFireAt: string | null;
  lastFiredAt: string | null;
  metadata: Record<string, unknown>;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface AutomationRun {
  runId: string;
  automationId: string;
  subjectKey: string;
  status: AutomationRunStatus;
  triggerReason: string;
  foldedCount: number;
  foldedEvents: Array<Record<string, unknown>>;
  precheckExitCode: number | null;
  precheckStdoutTail: string;
  precheckStderrTail: string;
  llmTokensUsed: number;
  targetRef: string;
  error: string;
  startedAt: string | null;
  finishedAt: string | null;
}

export interface WatchPrCompanion {
  watchId: string;
  managerId: string;
  entityKind: string;
  entityRef: string;
  state: string;
  maxAttempts: number;
}

export interface AutomationListResult {
  supported: boolean;
  automations: AutomationDefinition[];
}

export interface AutomationGetResult {
  supported: boolean;
  automation: AutomationDefinition | null;
  runs: AutomationRun[];
}

export interface AutomationRunsListResult {
  supported: boolean;
  runs: AutomationRun[];
}

export interface AutomationTriggerResult {
  supported: boolean;
  run: AutomationRun | null;
  folded: boolean;
  skipped: boolean;
}

export interface WatchPrResult {
  supported: boolean;
  automation: AutomationDefinition | null;
  watch: WatchPrCompanion | null;
  created: boolean;
}

interface ParsedV1Envelope {
  ok: boolean;
  result?: Record<string, unknown>;
  error?: {
    code?: string;
    message?: string;
    details?: Record<string, unknown>;
  };
}

function asNonEmptyString(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function toNonNegativeInt(raw: unknown, fallback = 0): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0
    ? Math.floor(raw)
    : fallback;
}

function toRecord(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === "object" && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};
}

function toRecordArray(raw: unknown): Array<Record<string, unknown>> {
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (item): item is Record<string, unknown> =>
      Boolean(item) && typeof item === "object" && !Array.isArray(item),
  );
}

function toStringArray(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((v): v is string => typeof v === "string" && v.trim().length > 0);
}

function normalizeKind(raw: unknown): AutomationKind {
  if (raw === "cron" || raw === "event" || raw === "watch_pr" || raw === "once") {
    return raw;
  }
  return "event";
}

function normalizeEventSource(raw: unknown): AutomationEventSource | null {
  if (
    raw === "webhook" ||
    raw === "entity_watch" ||
    raw === "internal_bus" ||
    raw === "work_item"
  ) {
    return raw;
  }
  return null;
}

function buildJsonAuthHeaders(
  bearerToken?: string | null,
  cookieHeader?: string | null,
): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (bearerToken && bearerToken.trim()) {
    headers.Authorization = `Bearer ${bearerToken.trim()}`;
  } else if (cookieHeader && cookieHeader.trim()) {
    headers.Cookie = cookieHeader.trim();
  }
  return headers;
}

function parseV1Envelope(rawBody: string): ParsedV1Envelope | null {
  if (!rawBody || !rawBody.trim()) return null;
  try {
    const parsed = JSON.parse(rawBody) as {
      status?: unknown;
      ok?: unknown;
      result?: unknown;
      error?: unknown;
    };
    if (!parsed || typeof parsed !== "object") return null;
    const isOk = parsed.status === "ok" || parsed.ok === true;
    const rawErr =
      parsed.error && typeof parsed.error === "object"
        ? (parsed.error as Record<string, unknown>)
        : null;
    return {
      ok: isOk,
      result:
        parsed.result && typeof parsed.result === "object" && !Array.isArray(parsed.result)
          ? (parsed.result as Record<string, unknown>)
          : undefined,
      error: rawErr
        ? {
            code: asNonEmptyString(rawErr.code) ?? undefined,
            message: asNonEmptyString(rawErr.message) ?? undefined,
            details:
              rawErr.details &&
              typeof rawErr.details === "object" &&
              !Array.isArray(rawErr.details)
                ? (rawErr.details as Record<string, unknown>)
                : undefined,
          }
        : undefined,
    };
  } catch {
    return null;
  }
}

function isUnsupportedOrDisabled(statusCode: number, envelope: ParsedV1Envelope | null): boolean {
  return (
    statusCode === 403 ||
    statusCode === 404 ||
    envelope?.error?.code === "not_found" ||
    envelope?.error?.code === "forbidden"
  );
}

function formatHttpFailure(
  actionLabel: string,
  statusCode: number,
  body: string,
  envelope: ParsedV1Envelope | null,
): Error {
  const detail = envelope?.error?.message || body.slice(0, 200) || "unknown error";
  return new Error(`${actionLabel} failed (HTTP ${statusCode}): ${detail}`);
}

export function parseAutomation(raw: unknown): AutomationDefinition | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const automationId = asNonEmptyString(r.automation_id);
  const name = asNonEmptyString(r.name);
  if (!automationId || !name) return null;

  return {
    automationId,
    name,
    kind: normalizeKind(r.kind),
    enabled: Boolean(r.enabled),
    managerId: asNonEmptyString(r.manager_id) ?? "manager",
    projectId: asNonEmptyString(r.project_id),
    cron: asNonEmptyString(r.cron),
    timezone: asNonEmptyString(r.timezone) ?? "UTC",
    eventSource: normalizeEventSource(r.event_source),
    eventFilter: toRecord(r.event_filter),
    precheckCommand: asNonEmptyString(r.precheck_command),
    precheckTimeoutSec: Math.max(1, toNonNegativeInt(r.precheck_timeout_sec, 30)),
    precheckWorkDir: typeof r.precheck_work_dir === "string" ? r.precheck_work_dir : "",
    subjectKeyTemplate:
      typeof r.subject_key_template === "string" ? r.subject_key_template : "",
    once: Boolean(r.once),
    deadlineAt: asNonEmptyString(r.deadline_at),
    firedOnceAt: asNonEmptyString(r.fired_once_at),
    targetSessionKey: asNonEmptyString(r.target_session_key),
    originDispatchId: asNonEmptyString(r.origin_dispatch_id),
    workItemId: asNonEmptyString(r.work_item_id),
    promptTemplate: typeof r.prompt_template === "string" ? r.prompt_template : "",
    entityRef: asNonEmptyString(r.entity_ref),
    maxFixAttempts: Math.max(1, toNonNegativeInt(r.max_fix_attempts, 2)),
    fixAttemptsUsed: toNonNegativeInt(r.fix_attempts_used, 0),
    whoCanAsk: toStringArray(r.who_can_ask),
    ownerGate: typeof r.owner_gate === "boolean" ? r.owner_gate : true,
    nextFireAt: asNonEmptyString(r.next_fire_at),
    lastFiredAt: asNonEmptyString(r.last_fired_at),
    metadata: toRecord(r.metadata),
    createdAt: asNonEmptyString(r.created_at),
    updatedAt: asNonEmptyString(r.updated_at),
  };
}

export function parseAutomationRun(raw: unknown): AutomationRun | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const runId = asNonEmptyString(r.run_id);
  const automationId = asNonEmptyString(r.automation_id);
  if (!runId || !automationId) return null;

  return {
    runId,
    automationId,
    subjectKey: typeof r.subject_key === "string" ? r.subject_key : "",
    status: asNonEmptyString(r.status) ?? "running",
    triggerReason: typeof r.trigger_reason === "string" ? r.trigger_reason : "",
    foldedCount: toNonNegativeInt(r.folded_count, 0),
    foldedEvents: toRecordArray(r.folded_events),
    precheckExitCode:
      typeof r.precheck_exit_code === "number" && Number.isFinite(r.precheck_exit_code)
        ? Math.floor(r.precheck_exit_code)
        : null,
    precheckStdoutTail:
      typeof r.precheck_stdout_tail === "string" ? r.precheck_stdout_tail : "",
    precheckStderrTail:
      typeof r.precheck_stderr_tail === "string" ? r.precheck_stderr_tail : "",
    llmTokensUsed: toNonNegativeInt(r.llm_tokens_used, 0),
    targetRef: typeof r.target_ref === "string" ? r.target_ref : "",
    error: typeof r.error === "string" ? r.error : "",
    startedAt: asNonEmptyString(r.started_at),
    finishedAt: asNonEmptyString(r.finished_at),
  };
}

export function parseWatchPrCompanion(raw: unknown): WatchPrCompanion | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const watchId = asNonEmptyString(r.watch_id);
  const entityRef = asNonEmptyString(r.entity_ref);
  if (!watchId || !entityRef) return null;
  return {
    watchId,
    managerId: asNonEmptyString(r.manager_id) ?? "manager",
    entityKind: asNonEmptyString(r.entity_kind) ?? "github_pr",
    entityRef,
    state: asNonEmptyString(r.state) ?? "active",
    maxAttempts: Math.max(1, toNonNegativeInt(r.max_attempts, 2)),
  };
}

/**
 * List automations via `POST /api/v1/automations/list`.
 * Gracefully degrades with `{ supported: false, automations: [] }` on 403/404.
 */
export async function listAutomations(
  params: ServerAuthParams & {
    kind?: AutomationKind;
    enabled?: boolean;
    managerId?: string;
    projectId?: string;
    limit?: number;
  },
): Promise<AutomationListResult> {
  const payload: Record<string, unknown> = {};
  if (params.kind) payload.kind = params.kind;
  if (typeof params.enabled === "boolean") payload.enabled = params.enabled;
  if (params.managerId) payload.manager_id = params.managerId;
  if (params.projectId) payload.project_id = params.projectId;
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    payload.limit = Math.max(1, Math.min(200, Math.floor(params.limit)));
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/automations/list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, automations: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("List automations", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected automations list request");
  }

  const rawRows = Array.isArray(envelope.result.automations) ? envelope.result.automations : [];
  const automations: AutomationDefinition[] = [];
  for (const row of rawRows) {
    const parsed = parseAutomation(row);
    if (parsed) automations.push(parsed);
  }
  return { supported: true, automations };
}

/**
 * Fetch one automation and its recent runs via `POST /api/v1/automations/get`.
 * Gracefully degrades with `{ supported: false, automation: null, runs: [] }` on 403/404.
 */
export async function getAutomation(
  params: ServerAuthParams & { automationId: string },
): Promise<AutomationGetResult> {
  const automationId = asNonEmptyString(params.automationId);
  if (!automationId) {
    throw new Error("automationId is required");
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/automations/get`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify({ automation_id: automationId }),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, automation: null, runs: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Get automation", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected automation get request");
  }

  const runs: AutomationRun[] = [];
  for (const row of Array.isArray(envelope.result.runs) ? envelope.result.runs : []) {
    const parsed = parseAutomationRun(row);
    if (parsed) runs.push(parsed);
  }
  return {
    supported: true,
    automation: parseAutomation(envelope.result.automation),
    runs,
  };
}

/**
 * List automation run history via `POST /api/v1/automations/runs_list`.
 * Gracefully degrades with `{ supported: false, runs: [] }` on 403/404.
 */
export async function listAutomationRuns(
  params: ServerAuthParams & {
    automationId?: string;
    status?: string;
    subjectKey?: string;
    limit?: number;
  },
): Promise<AutomationRunsListResult> {
  const payload: Record<string, unknown> = {};
  if (params.automationId) payload.automation_id = params.automationId;
  if (params.status) payload.status = params.status;
  if (params.subjectKey) payload.subject_key = params.subjectKey;
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    payload.limit = Math.max(1, Math.min(200, Math.floor(params.limit)));
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/automations/runs_list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, runs: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("List automation runs", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected automation runs request");
  }

  const runs: AutomationRun[] = [];
  for (const row of Array.isArray(envelope.result.runs) ? envelope.result.runs : []) {
    const parsed = parseAutomationRun(row);
    if (parsed) runs.push(parsed);
  }
  return { supported: true, runs };
}

/**
 * Manually trigger an automation via `POST /api/v1/automations/trigger`.
 * Gracefully degrades with `{ supported: false, run: null, folded: false, skipped: false }` on 403/404.
 */
export async function triggerAutomation(
  params: ServerAuthParams & {
    automationId: string;
    subjectKey?: string;
    eventPayload?: Record<string, unknown>;
    skipPrecheck?: boolean;
  },
): Promise<AutomationTriggerResult> {
  const automationId = asNonEmptyString(params.automationId);
  if (!automationId) {
    throw new Error("automationId is required");
  }
  const payload: Record<string, unknown> = { automation_id: automationId };
  if (params.subjectKey) payload.subject_key = params.subjectKey;
  if (params.eventPayload) payload.event_payload = params.eventPayload;
  if (typeof params.skipPrecheck === "boolean") payload.skip_precheck = params.skipPrecheck;

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/automations/trigger`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 10_000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, run: null, folded: false, skipped: false };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Trigger automation", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected automation trigger request");
  }

  return {
    supported: true,
    run: parseAutomationRun(envelope.result.run),
    folded: Boolean(envelope.result.folded),
    skipped: Boolean(envelope.result.skipped),
  };
}

/**
 * Register or update a watch-pr automation and companion entity_watch via `POST /api/v1/automations/watch_pr`.
 * Gracefully degrades with `{ supported: false, automation: null, watch: null, created: false }` on 403/404.
 */
export async function registerWatchPrAutomation(
  params: ServerAuthParams & {
    entityRef: string;
    managerId?: string;
    projectId?: string | null;
    name?: string;
    originDispatchId?: string | null;
    taskId?: string | null;
    targetSessionKey?: string | null;
    workItemId?: string | null;
    maxFixAttempts?: number;
    whoCanAsk?: string[];
    ownerGate?: boolean;
    prAuthor?: string | null;
    botAllowlist?: string[];
    precheckCommand?: string | null;
    precheckTimeoutSec?: number;
    precheckWorkDir?: string;
  },
): Promise<WatchPrResult> {
  const entityRef = asNonEmptyString(params.entityRef);
  if (!entityRef) {
    throw new Error("entityRef is required");
  }

  const payload: Record<string, unknown> = { entity_ref: entityRef };
  if (params.managerId) payload.manager_id = params.managerId;
  if (params.projectId !== undefined) payload.project_id = params.projectId;
  if (params.name) payload.name = params.name;
  if (params.originDispatchId !== undefined) payload.origin_dispatch_id = params.originDispatchId;
  if (params.taskId !== undefined) payload.task_id = params.taskId;
  if (params.targetSessionKey !== undefined) payload.target_session_key = params.targetSessionKey;
  if (params.workItemId !== undefined) payload.work_item_id = params.workItemId;
  if (typeof params.maxFixAttempts === "number" && Number.isFinite(params.maxFixAttempts)) {
    payload.max_fix_attempts = Math.max(1, Math.min(10, Math.floor(params.maxFixAttempts)));
  }
  if (Array.isArray(params.whoCanAsk)) payload.who_can_ask = params.whoCanAsk;
  if (typeof params.ownerGate === "boolean") payload.owner_gate = params.ownerGate;
  if (params.prAuthor !== undefined) payload.pr_author = params.prAuthor;
  if (Array.isArray(params.botAllowlist)) payload.bot_allowlist = params.botAllowlist;
  if (params.precheckCommand !== undefined) payload.precheck_command = params.precheckCommand;
  if (
    typeof params.precheckTimeoutSec === "number" &&
    Number.isFinite(params.precheckTimeoutSec)
  ) {
    payload.precheck_timeout_sec = Math.max(1, Math.min(300, Math.floor(params.precheckTimeoutSec)));
  }
  if (typeof params.precheckWorkDir === "string") {
    payload.precheck_work_dir = params.precheckWorkDir;
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/automations/watch_pr`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, automation: null, watch: null, created: false };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Register watch-pr automation", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected watch_pr request");
  }

  return {
    supported: true,
    automation: parseAutomation(envelope.result.automation),
    watch: parseWatchPrCompanion(envelope.result.watch),
    created: Boolean(envelope.result.created),
  };
}
