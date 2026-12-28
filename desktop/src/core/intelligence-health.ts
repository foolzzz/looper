import { type DesktopDoctorCheck, type DesktopDoctorReport } from "./desktop-service-manager";
import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export interface ModeCDoctorCheckSummary {
  id: string;
  status: string;
  ok: boolean;
  detail: string;
  remediation?: string | null;
}

export interface ModeCDoctorSummary {
  available: boolean;
  ok: boolean;
  passedCount: number;
  totalCount: number;
  failedCheckIds: string[];
  checks: ModeCDoctorCheckSummary[];
}

export interface IntelligenceHealthSummary {
  status: "ok" | "partial" | "unavailable";
  intelligenceAvailable: boolean;
  days: number;
  firstPassRatePct: number | null;
  memoryHitRatePct: number | null;
  activeOpenCircuits: number;
  unpricedRunsTotal: number;
  modeCDoctor: ModeCDoctorSummary;
  fetchedAt: string;
}

export type IntelligenceHttpRequestFn = typeof directHttpRequest;

export interface FetchIntelligenceHealthOptions {
  days?: number;
  timeoutMs?: number;
  isLocalServer?: boolean;
  localDoctorFn?: () => Promise<DesktopDoctorReport>;
  requestFn?: IntelligenceHttpRequestFn;
  nowFn?: () => Date;
}

interface ParsedV1Envelope {
  ok: boolean;
  result?: Record<string, unknown>;
}

const DEFAULT_TIMEOUT_MS = 3_500;
const DEFAULT_DAYS = 7;

function toRecord(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === "object" && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};
}

function toNonNegativeInt(raw: unknown, fallback = 0): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0
    ? Math.floor(raw)
    : fallback;
}

function toFiniteNumber(raw: unknown): number | null {
  return typeof raw === "number" && Number.isFinite(raw) ? raw : null;
}

function ratioToPct(raw: unknown): number | null {
  const num = toFiniteNumber(raw);
  if (num === null || num < 0) return null;
  const pct = num <= 1 ? num * 100 : num;
  return Math.round(Math.max(0, Math.min(100, pct)) * 10) / 10;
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

function parseEnvelope(rawBody: string): ParsedV1Envelope | null {
  const trimmed = rawBody.trim();
  if (!trimmed) return null;
  try {
    const parsed = JSON.parse(trimmed) as Record<string, unknown>;
    if (parsed.status === "ok" || parsed.ok === true) {
      return {
        ok: true,
        result: parsed.result && typeof parsed.result === "object" && !Array.isArray(parsed.result)
          ? (parsed.result as Record<string, unknown>)
          : parsed,
      };
    }
    if (parsed.status === "error" || parsed.ok === false) {
      return { ok: false };
    }
    return { ok: true, result: parsed };
  } catch {
    return null;
  }
}

function emptyModeCDoctor(): ModeCDoctorSummary {
  return {
    available: false,
    ok: false,
    passedCount: 0,
    totalCount: 0,
    failedCheckIds: [],
    checks: [],
  };
}

function normalizeDoctorChecks(rawChecks: unknown): ModeCDoctorCheckSummary[] {
  if (!Array.isArray(rawChecks)) return [];
  const out: ModeCDoctorCheckSummary[] = [];
  for (const item of rawChecks) {
    const rec = toRecord(item);
    const id = typeof rec.id === "string" && rec.id.trim() ? rec.id.trim() : "";
    if (!id) continue;
    out.push({
      id,
      status: typeof rec.status === "string" ? rec.status : rec.ok ? "pass" : "fail",
      ok: Boolean(rec.ok),
      detail: typeof rec.detail === "string" ? rec.detail : "",
      remediation:
        typeof rec.remediation === "string" || rec.remediation === null
          ? (rec.remediation as string | null)
          : undefined,
    });
  }
  return out;
}

export function normalizeDesktopDoctorReport(
  report: Pick<DesktopDoctorReport, "ok" | "checks" | "error"> | null | undefined,
): ModeCDoctorSummary {
  if (!report || !Array.isArray(report.checks) || report.checks.length === 0) {
    return emptyModeCDoctor();
  }
  const checks: ModeCDoctorCheckSummary[] = report.checks.map((c: DesktopDoctorCheck) => ({
    id: c.id,
    status: c.status,
    ok: Boolean(c.ok),
    detail: c.detail || "",
    remediation: c.remediation,
  }));
  const passedCount = checks.filter((c) => c.ok).length;
  const failedCheckIds = checks.filter((c) => !c.ok).map((c) => c.id);
  return {
    available: true,
    ok: Boolean(report.ok) && failedCheckIds.length === 0,
    passedCount,
    totalCount: checks.length,
    failedCheckIds,
    checks,
  };
}

async function withTimeout<T>(promise: Promise<T>, timeoutMs: number): Promise<T> {
  if (timeoutMs <= 0) return promise;
  let timer: ReturnType<typeof setTimeout> | null = null;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error("timeout")), timeoutMs);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function fetchIntelligenceLoopMetrics(
  auth: ServerAuthParams,
  days: number,
  timeoutMs: number,
  requestFn: IntelligenceHttpRequestFn,
): Promise<{
  available: boolean;
  days: number;
  firstPassRatePct: number | null;
  memoryHitRatePct: number | null;
  activeOpenCircuits: number;
  unpricedRunsTotal: number;
}> {
  const unavailable = {
    available: false,
    days,
    firstPassRatePct: null,
    memoryHitRatePct: null,
    activeOpenCircuits: 0,
    unpricedRunsTotal: 0,
  };

  try {
    const baseUrl = auth.baseUrl.replace(/\/+$/, "");
    const res = await requestFn({
      url: `${baseUrl}/api/v1/metrics/intelligence_loop`,
      method: "POST",
      headers: buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader),
      body: JSON.stringify({ days }),
      timeoutMs,
      pinnedSha256: auth.pinnedSha256,
    });
    if (res.statusCode === 404 || res.statusCode === 501 || res.statusCode === 403) {
      return unavailable;
    }
    if (res.statusCode < 200 || res.statusCode >= 300) {
      return unavailable;
    }
    const env = parseEnvelope(res.body);
    if (!env || !env.ok || !env.result) {
      return unavailable;
    }

    const result = env.result;
    const taskQuality = toRecord(result.task_quality);
    const firstPassRec = toRecord(taskQuality.first_pass_rate);
    const firstPassInsufficient = Boolean(firstPassRec.insufficient);
    const firstPassN = toNonNegativeInt(firstPassRec.n, 0);
    const firstPassRatePct =
      firstPassInsufficient || firstPassN <= 0
        ? null
        : ratioToPct(firstPassRec.rate ?? firstPassRec.value ?? firstPassRec.ratio);

    const unpricedRec = toRecord(taskQuality.unpriced_runs);
    const unpricedRunsTotal = toNonNegativeInt(unpricedRec.total, 0);

    const botMemory = toRecord(result.bot_memory);
    const hitRateRec = toRecord(botMemory.hit_rate);
    const eligibleTurns = toNonNegativeInt(hitRateRec.eligible_turns, 0);
    const memoryHitRatePct =
      eligibleTurns > 0
        ? ratioToPct(hitRateRec.ratio ?? hitRateRec.rate)
        : toFiniteNumber(botMemory.hit_rate) !== null
          ? ratioToPct(botMemory.hit_rate)
          : null;

    const routingHealth = toRecord(result.smart_routing_health);
    const activeOpenCircuits = toNonNegativeInt(routingHealth.active_open_circuits, 0);

    return {
      available: true,
      days: toNonNegativeInt(result.days, days) || days,
      firstPassRatePct,
      memoryHitRatePct,
      activeOpenCircuits,
      unpricedRunsTotal,
    };
  } catch {
    return unavailable;
  }
}

async function fetchRemoteDesktopDoctor(
  auth: ServerAuthParams,
  timeoutMs: number,
  requestFn: IntelligenceHttpRequestFn,
): Promise<ModeCDoctorSummary> {
  try {
    const baseUrl = auth.baseUrl.replace(/\/+$/, "");
    const res = await requestFn({
      url: `${baseUrl}/api/v1/browser/desktop_doctor`,
      method: "POST",
      headers: buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader),
      body: "{}",
      timeoutMs,
      pinnedSha256: auth.pinnedSha256,
    });
    if (res.statusCode === 404 || res.statusCode === 501 || res.statusCode === 403) {
      return emptyModeCDoctor();
    }
    if (res.statusCode < 200 || res.statusCode >= 300) {
      return emptyModeCDoctor();
    }
    const env = parseEnvelope(res.body);
    if (!env || !env.ok || !env.result) {
      return emptyModeCDoctor();
    }
    const checks = normalizeDoctorChecks(env.result.checks);
    if (checks.length === 0) {
      return emptyModeCDoctor();
    }
    const passedCount = checks.filter((c) => c.ok).length;
    const failedCheckIds = checks.filter((c) => !c.ok).map((c) => c.id);
    return {
      available: true,
      ok: Boolean(env.result.ok) && failedCheckIds.length === 0,
      passedCount,
      totalCount: checks.length,
      failedCheckIds,
      checks,
    };
  } catch {
    return emptyModeCDoctor();
  }
}

async function fetchModeCDoctorSummary(
  auth: ServerAuthParams,
  timeoutMs: number,
  options: FetchIntelligenceHealthOptions,
  requestFn: IntelligenceHttpRequestFn,
): Promise<ModeCDoctorSummary> {
  if (options.isLocalServer && typeof options.localDoctorFn === "function") {
    try {
      const report = await withTimeout(options.localDoctorFn(), timeoutMs);
      return normalizeDesktopDoctorReport(report);
    } catch {
      return emptyModeCDoctor();
    }
  }
  return fetchRemoteDesktopDoctor(auth, timeoutMs, requestFn);
}

/**
 * Fetches the unified intelligence-loop health and Mode C desktop doctor summary.
 * Never throws; unavailable endpoints (404/501/403/timeout) degrade gracefully per section.
 */
export async function fetchIntelligenceHealthSummary(
  auth: ServerAuthParams,
  options: FetchIntelligenceHealthOptions = {},
): Promise<IntelligenceHealthSummary> {
  const days = Math.max(1, Math.min(90, Math.floor(options.days ?? DEFAULT_DAYS)));
  const timeoutMs = Math.max(100, Math.floor(options.timeoutMs ?? DEFAULT_TIMEOUT_MS));
  const requestFn = options.requestFn ?? directHttpRequest;
  const nowFn = options.nowFn ?? (() => new Date());

  const [il, modeCDoctor] = await Promise.all([
    fetchIntelligenceLoopMetrics(auth, days, timeoutMs, requestFn),
    fetchModeCDoctorSummary(auth, timeoutMs, options, requestFn),
  ]);

  const status: IntelligenceHealthSummary["status"] =
    il.available && modeCDoctor.available
      ? "ok"
      : il.available || modeCDoctor.available
        ? "partial"
        : "unavailable";

  return {
    status,
    intelligenceAvailable: il.available,
    days: il.days,
    firstPassRatePct: il.firstPassRatePct,
    memoryHitRatePct: il.memoryHitRatePct,
    activeOpenCircuits: il.activeOpenCircuits,
    unpricedRunsTotal: il.unpricedRunsTotal,
    modeCDoctor,
    fetchedAt: nowFn().toISOString(),
  };
}

export interface IntelligenceHealthCache {
  get(key: string, loader: () => Promise<IntelligenceHealthSummary>, forceRefresh?: boolean): Promise<IntelligenceHealthSummary>;
  invalidate(key?: string): void;
}

export function createIntelligenceHealthCache(
  ttlMs = 15_000,
  nowMsFn: () => number = () => Date.now(),
): IntelligenceHealthCache {
  const entries = new Map<string, { expiresAt: number; value: IntelligenceHealthSummary }>();
  const inflight = new Map<string, Promise<IntelligenceHealthSummary>>();

  return {
    async get(key, loader, forceRefresh = false): Promise<IntelligenceHealthSummary> {
      const now = nowMsFn();
      if (!forceRefresh) {
        const cached = entries.get(key);
        if (cached && cached.expiresAt > now) {
          return cached.value;
        }
        const pending = inflight.get(key);
        if (pending) {
          return pending;
        }
      }

      const promise = loader()
        .then((value) => {
          entries.set(key, { expiresAt: nowMsFn() + ttlMs, value });
          return value;
        })
        .finally(() => {
          if (inflight.get(key) === promise) {
            inflight.delete(key);
          }
        });
      inflight.set(key, promise);
      return promise;
    },
    invalidate(key?: string): void {
      if (typeof key === "string") {
        entries.delete(key);
        inflight.delete(key);
      } else {
        entries.clear();
        inflight.clear();
      }
    },
  };
}
