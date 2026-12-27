import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export type RepoMergePolicyMode = "confirm_each" | "preapproved_envelope" | "auto_merge" | string;
export type MergePreapprovalStatus = "active" | "consumed" | "revoked" | "expired" | string;

export interface RepoMergePolicy {
  repo: string;
  policy: RepoMergePolicyMode;
  requireCiGreen: boolean;
  requireReviewClean: boolean;
  protectedPaths: string[];
  updatedBy: string;
  updatedAt: string | null;
  isDefault: boolean;
}

export interface MergePreapproval {
  preapprovalId: string;
  repo: string;
  workItemId: string | null;
  branchPattern: string;
  allowedPaths: string[];
  acceptanceCriteria: string;
  maxFilesChanged: number;
  status: MergePreapprovalStatus;
  approvedBy: string;
  expiresAt: string | null;
  consumedByPkgId: string | null;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface DecisionLedgerEntry {
  decisionId: string;
  managerId: string;
  sessionKey: string | null;
  workItemId: string | null;
  actionClass: string;
  requestedLevel: string;
  levelApplied: string;
  basisKind: string;
  basisRef: string;
  demoted: boolean;
  demoteReason: string;
  outcome: string;
  payloadSummary: Record<string, unknown>;
  createdAt: string | null;
}

export interface ContractGatePolicyResult {
  supported: boolean;
  policy: RepoMergePolicy | null;
}

export interface MergePreapprovalListResult {
  supported: boolean;
  preapprovals: MergePreapproval[];
}

export interface DecisionLedgerListResult {
  supported: boolean;
  decisions: DecisionLedgerEntry[];
}

export interface ContractGatesReadOnlySummary {
  supported: boolean;
  policy: RepoMergePolicy | null;
  activePreapprovals: MergePreapproval[];
  recentDecisions: DecisionLedgerEntry[];
  blockedDecisionsCount: number;
  demotedDecisionsCount: number;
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

function toStringArray(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((v): v is string => typeof v === "string" && v.trim().length > 0);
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

export function parseRepoMergePolicy(raw: unknown): RepoMergePolicy | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const repo = asNonEmptyString(r.repo);
  if (!repo) return null;
  return {
    repo,
    policy: asNonEmptyString(r.policy) ?? "confirm_each",
    requireCiGreen: typeof r.require_ci_green === "boolean" ? r.require_ci_green : true,
    requireReviewClean:
      typeof r.require_review_clean === "boolean" ? r.require_review_clean : true,
    protectedPaths: toStringArray(r.protected_paths),
    updatedBy: asNonEmptyString(r.updated_by) ?? "system",
    updatedAt: asNonEmptyString(r.updated_at),
    isDefault: Boolean(r.is_default),
  };
}

export function parseMergePreapproval(raw: unknown): MergePreapproval | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const preapprovalId = asNonEmptyString(r.preapproval_id);
  const repo = asNonEmptyString(r.repo);
  if (!preapprovalId || !repo) return null;
  return {
    preapprovalId,
    repo,
    workItemId: asNonEmptyString(r.work_item_id),
    branchPattern: asNonEmptyString(r.branch_pattern) ?? "codex/*",
    allowedPaths: toStringArray(r.allowed_paths),
    acceptanceCriteria:
      typeof r.acceptance_criteria === "string" ? r.acceptance_criteria : "",
    maxFilesChanged: toNonNegativeInt(r.max_files_changed, 50),
    status: asNonEmptyString(r.status) ?? "active",
    approvedBy: asNonEmptyString(r.approved_by) ?? "operator",
    expiresAt: asNonEmptyString(r.expires_at),
    consumedByPkgId: asNonEmptyString(r.consumed_by_pkg_id),
    createdAt: asNonEmptyString(r.created_at),
    updatedAt: asNonEmptyString(r.updated_at),
  };
}

export function parseDecisionLedgerEntry(raw: unknown): DecisionLedgerEntry | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  const decisionId = asNonEmptyString(r.decision_id);
  if (!decisionId) return null;
  return {
    decisionId,
    managerId: asNonEmptyString(r.manager_id) ?? "manager",
    sessionKey: asNonEmptyString(r.session_key),
    workItemId: asNonEmptyString(r.work_item_id),
    actionClass: asNonEmptyString(r.action_class) ?? "",
    requestedLevel: asNonEmptyString(r.requested_level) ?? "",
    levelApplied: asNonEmptyString(r.level_applied) ?? "",
    basisKind: asNonEmptyString(r.basis_kind) ?? "none",
    basisRef: typeof r.basis_ref === "string" ? r.basis_ref : "",
    demoted: Boolean(r.demoted),
    demoteReason: typeof r.demote_reason === "string" ? r.demote_reason : "",
    outcome: asNonEmptyString(r.outcome) ?? "",
    payloadSummary: toRecord(r.payload_summary),
    createdAt: asNonEmptyString(r.created_at),
  };
}

/**
 * Fetch the effective merge gate policy for a repository via `POST /api/v1/contract_gates/policy_get`.
 * Gracefully degrades with `{ supported: false, policy: null }` on 403/404.
 */
export async function getContractGatePolicy(
  params: ServerAuthParams & { repo: string },
): Promise<ContractGatePolicyResult> {
  const repo = asNonEmptyString(params.repo);
  if (!repo) {
    throw new Error("repo is required");
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/contract_gates/policy_get`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify({ repo }),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, policy: null };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("Get contract gate policy", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected contract gate policy request");
  }

  return {
    supported: true,
    policy: parseRepoMergePolicy(envelope.result.policy),
  };
}

/**
 * List merge preapproval envelopes via `POST /api/v1/contract_gates/preapproval_list`.
 * Gracefully degrades with `{ supported: false, preapprovals: [] }` on 403/404.
 */
export async function listMergePreapprovals(
  params: ServerAuthParams & {
    repo?: string;
    status?: MergePreapprovalStatus;
    limit?: number;
  },
): Promise<MergePreapprovalListResult> {
  const payload: Record<string, unknown> = {};
  if (params.repo) payload.repo = params.repo;
  if (params.status) payload.status = params.status;
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    payload.limit = Math.max(1, Math.min(200, Math.floor(params.limit)));
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/contract_gates/preapproval_list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, preapprovals: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("List merge preapprovals", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected preapproval list request");
  }

  const preapprovals: MergePreapproval[] = [];
  for (const row of Array.isArray(envelope.result.preapprovals)
    ? envelope.result.preapprovals
    : []) {
    const parsed = parseMergePreapproval(row);
    if (parsed) preapprovals.push(parsed);
  }
  return { supported: true, preapprovals };
}

/**
 * List autonomous decision ledger entries via `POST /api/v1/contract_gates/decisions_list`.
 * Gracefully degrades with `{ supported: false, decisions: [] }` on 403/404.
 */
export async function listContractGateDecisions(
  params: ServerAuthParams & {
    managerId?: string;
    actionClass?: string;
    basisKind?: string;
    demotedOnly?: boolean;
    limit?: number;
  },
): Promise<DecisionLedgerListResult> {
  const payload: Record<string, unknown> = {};
  if (params.managerId) payload.manager_id = params.managerId;
  if (params.actionClass) payload.action_class = params.actionClass;
  if (params.basisKind) payload.basis_kind = params.basisKind;
  if (typeof params.demotedOnly === "boolean") payload.demoted_only = params.demotedOnly;
  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    payload.limit = Math.max(1, Math.min(200, Math.floor(params.limit)));
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/contract_gates/decisions_list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });

  const envelope = parseV1Envelope(res.body);
  if (isUnsupportedOrDisabled(res.statusCode, envelope)) {
    return { supported: false, decisions: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw formatHttpFailure("List contract gate decisions", res.statusCode, res.body, envelope);
  }
  if (!envelope?.ok || !envelope.result) {
    throw new Error(envelope?.error?.message || "Server rejected decisions list request");
  }

  const decisions: DecisionLedgerEntry[] = [];
  for (const row of Array.isArray(envelope.result.decisions) ? envelope.result.decisions : []) {
    const parsed = parseDecisionLedgerEntry(row);
    if (parsed) decisions.push(parsed);
  }
  return { supported: true, decisions };
}

/**
 * Fetch a read-only summary of Contract Gates state (optional repo policy, active preapprovals,
 * and recent decision ledger entries). Gracefully degrades with `supported: false` on 403/404.
 */
export async function fetchContractGatesSummary(
  params: ServerAuthParams & {
    repo?: string;
    limit?: number;
  },
): Promise<ContractGatesReadOnlySummary> {
  const limit = params.limit ?? 20;
  const [policyRes, preapprovalsRes, decisionsRes] = await Promise.all([
    params.repo
      ? getContractGatePolicy({ ...params, repo: params.repo })
      : Promise.resolve<ContractGatePolicyResult>({ supported: true, policy: null }),
    listMergePreapprovals({ ...params, repo: params.repo, status: "active", limit }),
    listContractGateDecisions({ ...params, limit }),
  ]);

  const supported =
    (params.repo ? policyRes.supported : true) &&
    preapprovalsRes.supported &&
    decisionsRes.supported;

  if (!supported) {
    return {
      supported: false,
      policy: null,
      activePreapprovals: [],
      recentDecisions: [],
      blockedDecisionsCount: 0,
      demotedDecisionsCount: 0,
    };
  }

  const decisions = decisionsRes.decisions;
  const blockedDecisionsCount = decisions.filter((d) => d.outcome === "blocked").length;
  const demotedDecisionsCount = decisions.filter((d) => d.demoted).length;

  return {
    supported: true,
    policy: policyRes.policy,
    activePreapprovals: preapprovalsRes.preapprovals,
    recentDecisions: decisions,
    blockedDecisionsCount,
    demotedDecisionsCount,
  };
}
