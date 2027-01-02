import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import os from "node:os";
import path from "node:path";
import type { PeerCertificate } from "node:tls";
import { computeDerSha256Hex, normalizeCertFingerprint } from "./tls-pinning";
import { type RawGateListRow, type TrayGateItem, extractTrayGateItem } from "./tray-controller";

export const DEFAULT_LOCAL_URL = "http://127.0.0.1:8767";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export interface ParsedSessionCookie {
  url: string;
  name: string;
  value: string;
  path: string;
  httpOnly: boolean;
  secure: boolean;
  sameSite: "strict" | "lax" | "no_restriction";
  expirationDate?: number;
}

export interface SafeStorageLike {
  isEncryptionAvailable(): boolean;
  encryptString(plaintext: string): Buffer;
  decryptString(encrypted: Buffer): string;
}

/**
 * Strictly checks whether a URL targets the local machine's loopback interface
 * (`127.0.0.1`, `localhost`, or `[::1]`) over http/https.
 * Local operator credentials must NEVER be sent to any non-loopback host.
 */
export function isLoopbackUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl.trim());
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return false;
    }
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}

/**
 * Determines whether a server entry is eligible for zero-login local loopback auto-auth.
 * Strictly refuses any non-loopback host and preserves explicit paired `device_token` servers.
 */
export function shouldAutoAuthLocalServer(
  server: { kind: string; authMode: string },
  targetUrl: string,
): boolean {
  if (!isLoopbackUrl(targetUrl)) {
    return false;
  }
  return server.kind === "local" || server.authMode === "cookie";
}

/**
 * Returns true when `navUrl` is a redirect/navigation to the server's `/login` page
 * (without a one-time `?code=` query parameter) on the exact same origin as `targetUrl`.
 */
export function isLoginRedirectUrl(navUrl: string, targetUrl: string): boolean {
  try {
    const nav = new URL(navUrl);
    const target = new URL(targetUrl);
    if (nav.origin !== target.origin) {
      return false;
    }
    return nav.pathname === "/login" && !nav.searchParams.has("code");
  } catch {
    return false;
  }
}

const SAFE_STORAGE_ENC_PREFIX = "v1:enc:";
const SAFE_STORAGE_PLAIN_PREFIX = "v1:plain:";

export type SecretDecodeStatus = "ok" | "unavailable" | "corrupt" | "empty";

export interface SecretDecodeResult {
  status: SecretDecodeStatus;
  value: string | null;
}

function isLikelyPlaintextToken(buf: Buffer): boolean {
  if (buf.length === 0) return false;
  const text = buf.toString("utf8");
  if (text.includes("\uFFFD")) return false;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) {
      return false;
    }
  }
  return Buffer.from(text, "utf8").equals(buf);
}

export function encryptSecretSafe(plaintext: string, storage: SafeStorageLike): string {
  try {
    if (storage.isEncryptionAvailable()) {
      return `${SAFE_STORAGE_ENC_PREFIX}${storage.encryptString(plaintext).toString("base64")}`;
    }
  } catch {
    // Fall back to explicit plain-base64 envelope if OS keychain access fails.
  }
  return `${SAFE_STORAGE_PLAIN_PREFIX}${Buffer.from(plaintext, "utf8").toString("base64")}`;
}

export function decryptSecretSafeDetailed(
  encoded: string | null | undefined,
  storage: SafeStorageLike,
): SecretDecodeResult {
  if (!encoded) {
    return { status: "empty", value: null };
  }
  if (encoded.startsWith(SAFE_STORAGE_ENC_PREFIX)) {
    if (!storage.isEncryptionAvailable()) {
      return { status: "unavailable", value: null };
    }
    try {
      const buf = Buffer.from(encoded.slice(SAFE_STORAGE_ENC_PREFIX.length), "base64");
      return { status: "ok", value: storage.decryptString(buf) };
    } catch {
      return { status: "corrupt", value: null };
    }
  }
  if (encoded.startsWith(SAFE_STORAGE_PLAIN_PREFIX)) {
    try {
      const buf = Buffer.from(encoded.slice(SAFE_STORAGE_PLAIN_PREFIX.length), "base64");
      return { status: "ok", value: buf.toString("utf8") };
    } catch {
      return { status: "corrupt", value: null };
    }
  }
  // Legacy unprefixed payload: handle gracefully without misinterpreting ciphertext as UTF-8.
  try {
    const buf = Buffer.from(encoded, "base64");
    if (storage.isEncryptionAvailable()) {
      try {
        return { status: "ok", value: storage.decryptString(buf) };
      } catch {
        if (isLikelyPlaintextToken(buf)) {
          return { status: "ok", value: buf.toString("utf8") };
        }
        return { status: "corrupt", value: null };
      }
    }
    if (isLikelyPlaintextToken(buf)) {
      return { status: "ok", value: buf.toString("utf8") };
    }
    return { status: "unavailable", value: null };
  } catch {
    return { status: "corrupt", value: null };
  }
}

export function decryptSecretSafe(
  encoded: string | null | undefined,
  storage: SafeStorageLike,
): string | null {
  return decryptSecretSafeDetailed(encoded, storage).value;
}

export function parseSetCookieHeader(
  rawHeader: string,
  originUrl: string,
  nowMs: number = Date.now(),
): ParsedSessionCookie | null {
  const parts = rawHeader.split(";").map((part) => part.trim()).filter(Boolean);
  if (parts.length === 0) return null;
  const eqIdx = parts[0].indexOf("=");
  if (eqIdx <= 0) return null;
  const name = parts[0].slice(0, eqIdx).trim();
  const value = parts[0].slice(eqIdx + 1).trim();
  if (!name || !value) return null;

  let cookiePath = "/";
  let httpOnly = false;
  let secure = false;
  let sameSite: "strict" | "lax" | "no_restriction" = "strict";
  let expirationDate: number | undefined;

  for (let i = 1; i < parts.length; i += 1) {
    const attr = parts[i];
    const attrEq = attr.indexOf("=");
    const attrName = (attrEq >= 0 ? attr.slice(0, attrEq) : attr).trim().toLowerCase();
    const attrVal = attrEq >= 0 ? attr.slice(attrEq + 1).trim() : "";

    if (attrName === "httponly") {
      httpOnly = true;
    } else if (attrName === "secure") {
      secure = true;
    } else if (attrName === "path" && attrVal) {
      cookiePath = attrVal;
    } else if (attrName === "samesite") {
      const lower = attrVal.toLowerCase();
      if (lower === "strict") sameSite = "strict";
      else if (lower === "lax") sameSite = "lax";
      else if (lower === "none") sameSite = "no_restriction";
    } else if (attrName === "max-age") {
      const seconds = Number(attrVal);
      if (!Number.isFinite(seconds) || seconds <= 0) {
        return null;
      }
      expirationDate = Math.floor(nowMs / 1000) + Math.floor(seconds);
    } else if (attrName === "expires" && expirationDate === undefined) {
      const parsedTs = Date.parse(attrVal);
      if (Number.isFinite(parsedTs)) {
        if (parsedTs <= nowMs) {
          return null;
        }
        expirationDate = Math.floor(parsedTs / 1000);
      }
    }
  }

  return {
    url: new URL(originUrl).origin,
    name,
    value,
    path: cookiePath,
    httpOnly,
    secure,
    sameSite,
    ...(expirationDate !== undefined ? { expirationDate } : {}),
  };
}

export class LocalAutoAuthGuard {
  private readonly maxAttempts: number;
  private readonly windowMs: number;
  private readonly cooldownMs: number;
  private readonly now: () => number;
  private attemptTimestamps: number[] = [];
  private lastAttemptAt = 0;
  private inFlight = false;
  private inFlightPromise: Promise<boolean> | null = null;

  constructor(options?: {
    maxAttempts?: number;
    windowMs?: number;
    cooldownMs?: number;
    now?: () => number;
  }) {
    this.maxAttempts = Math.max(1, options?.maxAttempts ?? 2);
    this.windowMs = Math.max(1000, options?.windowMs ?? 30_000);
    this.cooldownMs = Math.max(0, options?.cooldownMs ?? 1_500);
    this.now = options?.now ?? (() => Date.now());
  }

  reset(): void {
    this.attemptTimestamps = [];
    this.lastAttemptAt = 0;
  }

  async run(
    action: () => Promise<boolean>,
  ): Promise<{ ok: boolean; skipped?: "in_flight" | "rate_limited" }> {
    if (this.inFlight) {
      return { ok: false, skipped: "in_flight" };
    }
    const now = this.now();
    this.attemptTimestamps = this.attemptTimestamps.filter((ts) => now - ts < this.windowMs);
    if (
      this.attemptTimestamps.length >= this.maxAttempts ||
      (this.lastAttemptAt > 0 && now - this.lastAttemptAt < this.cooldownMs)
    ) {
      return { ok: false, skipped: "rate_limited" };
    }
    this.attemptTimestamps.push(now);
    this.lastAttemptAt = now;
    this.inFlight = true;
    const promise = (async () => {
      try {
        return await action();
      } finally {
        this.inFlight = false;
        this.inFlightPromise = null;
      }
    })();
    this.inFlightPromise = promise;
    const ok = await promise;
    return { ok };
  }

  /**
   * Coalesces concurrent recovery callers onto the same in-flight auth exchange
   * so multiple windows losing their session simultaneously all receive the outcome.
   */
  async runCoalesced(
    action: () => Promise<boolean>,
  ): Promise<{ ok: boolean; shared?: boolean; skipped?: "rate_limited" }> {
    if (this.inFlightPromise) {
      const ok = await this.inFlightPromise;
      return { ok, shared: true };
    }
    const res = await this.run(action);
    if (res.skipped === "rate_limited") {
      return { ok: false, skipped: "rate_limited" };
    }
    return { ok: res.ok };
  }
}

export interface PoolProviderSummary {
  providerId: string;
  activeCount: number;
  exhaustedCount: number;
  totalCount: number;
  highestUtilizationPct: number | null;
}

export interface ServerLiveSummary {
  reachable: boolean;
  version: string | null;
  runningTasks: number;
  attentionTasks: number;
  readyTasks: number;
  managerBusy: boolean;
  poolProviders: PoolProviderSummary[];
  error?: string;
}

export interface DirectHttpResponse {
  statusCode: number;
  headers: http.IncomingHttpHeaders;
  body: string;
}

export function resolveRuntimeRoot(env: NodeJS.ProcessEnv = process.env): string {
  const override = env.LOOPER_RUNTIME_ROOT?.trim();
  if (override) {
    return path.resolve(override);
  }
  return path.join(os.homedir(), ".looper");
}

function normalizeConnectHost(host: string): string {
  const trimmed = host.trim();
  if (!trimmed || trimmed === "0.0.0.0" || trimmed === "*") {
    return "127.0.0.1";
  }
  if (trimmed === "::" || trimmed === "[::]") {
    return "[::1]";
  }
  if (trimmed.includes(":") && !trimmed.startsWith("[")) {
    return `[${trimmed}]`;
  }
  return trimmed;
}

export function discoverLocalServerUrl(runtimeRoot: string = resolveRuntimeRoot()): string {
  const addrFile = path.join(runtimeRoot, "server-address.json");
  try {
    const raw = fs.readFileSync(addrFile, "utf8");
    const parsed = JSON.parse(raw) as { host?: unknown; port?: unknown; tls?: unknown };
    const port = typeof parsed.port === "number" && Number.isInteger(parsed.port) && parsed.port > 0 && parsed.port <= 65535
      ? parsed.port
      : 8767;
    const host = typeof parsed.host === "string" ? normalizeConnectHost(parsed.host) : "127.0.0.1";
    const scheme = parsed.tls === true ? "https" : "http";
    return `${scheme}://${host}:${port}`;
  } catch {
    return DEFAULT_LOCAL_URL;
  }
}

export function readOperatorToken(
  runtimeRoot: string = resolveRuntimeRoot(),
  expectedUid: number | undefined = typeof process.getuid === "function" ? process.getuid() : undefined,
): string | null {
  const tokenPath = path.join(runtimeRoot, "operator-token");
  try {
    const stat = fs.lstatSync(tokenPath);
    if (stat.isSymbolicLink() || !stat.isFile()) {
      return null;
    }
    if (expectedUid !== undefined && stat.uid !== expectedUid) {
      return null;
    }
    if ((stat.mode & 0o077) !== 0) {
      return null;
    }
    const token = fs.readFileSync(tokenPath, "utf8").trim();
    return token.length > 0 ? token : null;
  } catch {
    return null;
  }
}

/**
 * Direct Node HTTP/HTTPS request helper that bypasses system HTTP proxy env vars
 * and enforces optional DER SHA-256 certificate pinning fail-closed for HTTPS.
 */
export function directHttpRequest(params: {
  url: string;
  method?: "GET" | "POST";
  headers?: Record<string, string>;
  body?: string;
  timeoutMs?: number;
  pinnedSha256?: string | null;
}): Promise<DirectHttpResponse> {
  const { url, method = "GET", headers = {}, body, timeoutMs = 5000, pinnedSha256 } = params;
  const parsed = new URL(url);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return Promise.reject(new Error(`Unsupported protocol: ${parsed.protocol}`));
  }

  let normalizedPin: string | null = null;
  if (pinnedSha256 && pinnedSha256.trim()) {
    normalizedPin = normalizeCertFingerprint(pinnedSha256);
  }

  return new Promise((resolve, reject) => {
    const reqHeaders: Record<string, string> = { ...headers };
    if (body !== undefined && !("Content-Length" in reqHeaders)) {
      reqHeaders["Content-Length"] = String(Buffer.byteLength(body, "utf8"));
    }

    const commonOpts: http.RequestOptions = {
      protocol: parsed.protocol,
      hostname: parsed.hostname,
      port: parsed.port || (parsed.protocol === "https:" ? 443 : 80),
      path: `${parsed.pathname}${parsed.search}`,
      method,
      headers: reqHeaders,
      timeout: timeoutMs,
      agent: false,
    };

    const onResponse = (res: http.IncomingMessage) => {
      const chunks: Buffer[] = [];
      res.on("data", (chunk: Buffer | string) => {
        chunks.push(typeof chunk === "string" ? Buffer.from(chunk) : chunk);
      });
      res.on("end", () => {
        resolve({
          statusCode: res.statusCode ?? 0,
          headers: res.headers,
          body: Buffer.concat(chunks).toString("utf8"),
        });
      });
      res.on("error", reject);
    };

    let req: http.ClientRequest;
    if (parsed.protocol === "https:") {
      const httpsOpts: https.RequestOptions = {
        ...commonOpts,
        rejectUnauthorized: normalizedPin ? false : true,
        checkServerIdentity: normalizedPin
          ? (_host: string, cert: PeerCertificate) => {
              if (!cert || !cert.raw || cert.raw.length === 0) {
                return new Error("Missing server certificate DER bytes");
              }
              const actual = computeDerSha256Hex(cert.raw);
              if (actual !== normalizedPin) {
                return new Error(`TLS certificate pin mismatch (got sha256:${actual})`);
              }
              return undefined;
            }
          : undefined,
      };
      req = https.request(httpsOpts, onResponse);
      if (normalizedPin) {
        req.on("socket", (socket) => {
          socket.on("secureConnect", () => {
            const tlsSocket = socket as import("node:tls").TLSSocket;
            const peerCert = tlsSocket.getPeerCertificate(false);
            if (!peerCert || !peerCert.raw || peerCert.raw.length === 0) {
              req.destroy(new Error("Missing peer certificate for pinned TLS verification"));
              return;
            }
            const actual = computeDerSha256Hex(peerCert.raw);
            if (actual !== normalizedPin) {
              req.destroy(new Error(`TLS certificate pin mismatch (got sha256:${actual})`));
            }
          });
        });
      }
    } else {
      req = http.request(commonOpts, onResponse);
    }

    req.on("timeout", () => {
      req.destroy(new Error(`Request timed out after ${timeoutMs}ms`));
    });
    req.on("error", reject);

    if (body !== undefined) {
      req.write(body);
    }
    req.end();
  });
}

export async function requestLocalSignInUrl(
  baseUrl: string,
  token: string,
  pinnedSha256?: string | null,
): Promise<string> {
  if (!isLoopbackUrl(baseUrl)) {
    throw new Error("Refusing local operator sign-in for non-loopback host");
  }
  const origin = new URL(baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/sign_in_link`,
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: "{}",
    timeoutMs: 4000,
    pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`sign_in_link failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }
  const parsed = JSON.parse(res.body) as { path?: unknown };
  if (typeof parsed.path !== "string" || !parsed.path.startsWith("/login?code=")) {
    throw new Error("sign_in_link returned an unexpected login path");
  }
  return `${origin}${parsed.path}`;
}

/**
 * Exchanges the local loopback operator token for a fresh `HttpOnly` browser session cookie
 * via `/api/sign_in_link` -> `GET /login?code=...` without sending any stale cookies.
 * Strictly refuses any non-loopback target URL.
 */
export async function exchangeLocalSessionCookie(params: {
  baseUrl: string;
  token: string;
  timeoutMs?: number;
  pinnedSha256?: string | null;
  nowMs?: number;
}): Promise<ParsedSessionCookie> {
  const { baseUrl, token, timeoutMs = 4000, pinnedSha256, nowMs = Date.now() } = params;
  if (!isLoopbackUrl(baseUrl)) {
    throw new Error("Refusing local session cookie exchange for non-loopback host");
  }
  const signInUrl = await requestLocalSignInUrl(baseUrl, token, pinnedSha256);
  const res = await directHttpRequest({
    url: signInUrl,
    method: "GET",
    headers: {
      Accept: "text/html,application/xhtml+xml",
    },
    timeoutMs,
    pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 400) {
    throw new Error(`sign-in code redemption failed with HTTP ${res.statusCode}`);
  }
  const rawSetCookie = res.headers["set-cookie"];
  const headerList = Array.isArray(rawSetCookie)
    ? rawSetCookie
    : typeof rawSetCookie === "string"
      ? [rawSetCookie]
      : [];
  const parsedCookies = headerList
    .map((entry) => parseSetCookieHeader(entry, baseUrl, nowMs))
    .filter((cookie): cookie is ParsedSessionCookie => cookie !== null);

  const preferred =
    parsedCookies.find((c) => c.name.startsWith("looper_session_")) ??
    parsedCookies.find((c) => c.httpOnly) ??
    parsedCookies[0];
  if (!preferred) {
    throw new Error("sign-in code redemption did not return a session cookie");
  }
  return preferred;
}

function buildAuthHeaders(bearerToken?: string | null, cookieHeader?: string | null): Record<string, string> {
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

function parsePoolSummary(rawBody: string): PoolProviderSummary[] {
  try {
    const parsed = JSON.parse(rawBody) as {
      status?: string;
      result?: {
        providers?: Array<{
          provider_id?: string;
          accounts?: Array<{
            status?: string;
            cooldowns?: Array<{ active?: boolean }>;
            windows?: Array<{ status?: string; utilization?: number | null }>;
          }>;
        }>;
      };
    };
    if (parsed.status !== "ok" || !Array.isArray(parsed.result?.providers)) {
      return [];
    }
    const summaries: PoolProviderSummary[] = [];
    for (const provider of parsed.result.providers) {
      const providerId = typeof provider.provider_id === "string" ? provider.provider_id : "";
      const accounts = Array.isArray(provider.accounts) ? provider.accounts : [];
      if (!providerId || accounts.length === 0) continue;
      let activeCount = 0;
      let exhaustedCount = 0;
      let highestUtil: number | null = null;
      for (const acct of accounts) {
        if (acct.status === "active") {
          activeCount += 1;
        }
        const hasActiveCooldown = Array.isArray(acct.cooldowns) && acct.cooldowns.some((c) => c?.active);
        const windows = Array.isArray(acct.windows) ? acct.windows : [];
        let rejected = false;
        for (const win of windows) {
          if (win?.status === "rejected") {
            rejected = true;
          }
          if (typeof win?.utilization === "number" && Number.isFinite(win.utilization)) {
            const pct = Math.round(win.utilization <= 1 ? win.utilization * 100 : win.utilization);
            highestUtil = highestUtil === null ? pct : Math.max(highestUtil, pct);
          }
        }
        if (hasActiveCooldown || rejected) {
          exhaustedCount += 1;
        }
      }
      summaries.push({
        providerId,
        activeCount,
        exhaustedCount,
        totalCount: accounts.length,
        highestUtilizationPct: highestUtil,
      });
    }
    return summaries;
  } catch {
    return [];
  }
}

export async function fetchServerSummary(params: {
  baseUrl: string;
  bearerToken?: string | null;
  cookieHeader?: string | null;
  pinnedSha256?: string | null;
  timeoutMs?: number;
}): Promise<ServerLiveSummary> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 4000 } = params;
  const origin = new URL(baseUrl).origin;
  const headers = buildAuthHeaders(bearerToken, cookieHeader);

  try {
    const overviewRes = await directHttpRequest({
      url: `${origin}/api/v1/system/overview`,
      method: "POST",
      headers,
      body: "{}",
      timeoutMs,
      pinnedSha256,
    });
    if (overviewRes.statusCode < 200 || overviewRes.statusCode >= 300) {
      return {
        reachable: overviewRes.statusCode === 401 || overviewRes.statusCode === 403,
        version: null,
        runningTasks: 0,
        attentionTasks: 0,
        readyTasks: 0,
        managerBusy: false,
        poolProviders: [],
        error: `HTTP ${overviewRes.statusCode}`,
      };
    }

    const overviewData = JSON.parse(overviewRes.body) as {
      status?: string;
      result?: {
        version?: string;
        tasks?: Record<string, number>;
        agents?: { manager?: { state?: string } | null };
      };
    };
    const result = overviewData.result ?? {};
    const tasks = result.tasks ?? {};

    let poolProviders: PoolProviderSummary[] = [];
    try {
      const poolRes = await directHttpRequest({
        url: `${origin}/api/v1/provider_pool/list`,
        method: "POST",
        headers,
        body: "{}",
        timeoutMs,
        pinnedSha256,
      });
      if (poolRes.statusCode >= 200 && poolRes.statusCode < 300) {
        poolProviders = parsePoolSummary(poolRes.body);
      }
    } catch {
      // Older Looper servers without Phase E1 do not expose /api/v1/provider_pool/list.
    }

    return {
      reachable: true,
      version: typeof result.version === "string" ? result.version : null,
      runningTasks: Number(tasks.in_progress ?? tasks.running ?? 0),
      attentionTasks: Number(tasks.attention ?? 0),
      readyTasks: Number(tasks.ready ?? 0),
      managerBusy: result.agents?.manager?.state === "busy",
      poolProviders,
    };
  } catch (err) {
    return {
      reachable: false,
      version: null,
      runningTasks: 0,
      attentionTasks: 0,
      readyTasks: 0,
      managerBusy: false,
      poolProviders: [],
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

export interface ServerAuthParams {
  baseUrl: string;
  bearerToken?: string | null;
  cookieHeader?: string | null;
  pinnedSha256?: string | null;
  timeoutMs?: number;
}

export interface QuickAskTargetRef {
  kind: "manager" | "planner" | "task" | "specialist" | "live_worker";
  id?: string;
  taskId?: string;
  specialistId?: string;
  projectId?: string | null;
  dispatchId?: string;
  sessionId?: string | null;
}

export interface OperatorChatTargetItem {
  kind: "manager" | "planner";
  id: string;
  taskId?: string;
  name: string;
  status?: string;
  requirement?: string;
  canSend: boolean;
}

export interface ChatMessagePreview {
  messageId: string;
  role: string;
  content: string;
  createdAt: string;
}

export interface QuickAskAttachmentPayload {
  filename: string;
  content_base64: string;
}

export async function fetchWaitingUserGates(
  params: ServerAuthParams & { limit?: number },
): Promise<{ gates: TrayGateItem[]; total: number }> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 4000, limit = 3 } = params;
  const origin = new URL(baseUrl).origin;
  const headers = buildAuthHeaders(bearerToken, cookieHeader);
  try {
    const res = await directHttpRequest({
      url: `${origin}/api/v1/ops/gates/list`,
      method: "POST",
      headers,
      body: JSON.stringify({ state: "open", waiting_on: "user", limit }),
      timeoutMs,
      pinnedSha256,
    });
    if (res.statusCode < 200 || res.statusCode >= 300) {
      return { gates: [], total: 0 };
    }
    const parsed = JSON.parse(res.body) as {
      status?: string;
      result?: {
        gates?: RawGateListRow[];
        total?: number;
        counts?: { waiting_user?: number };
      };
    };
    if (parsed.status !== "ok" || !parsed.result) {
      return { gates: [], total: 0 };
    }
    const rawGates = Array.isArray(parsed.result.gates) ? parsed.result.gates : [];
    const gates: TrayGateItem[] = [];
    for (const row of rawGates) {
      const item = extractTrayGateItem(row);
      if (item) gates.push(item);
    }
    const total =
      typeof parsed.result.counts?.waiting_user === "number"
        ? parsed.result.counts.waiting_user
        : typeof parsed.result.total === "number"
          ? parsed.result.total
          : gates.length;
    return { gates: gates.slice(0, limit), total };
  } catch {
    return { gates: [], total: 0 };
  }
}

/**
 * Check `/api/v1/attention/settings_get` first and ONLY call `/api/v1/attention/summary`
 * when attention is explicitly enabled. Returns null when disabled or unavailable.
 */
export async function fetchAttentionCountIfEnabled(params: ServerAuthParams): Promise<number | null> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 4000 } = params;
  const origin = new URL(baseUrl).origin;
  const headers = buildAuthHeaders(bearerToken, cookieHeader);
  try {
    const settingsRes = await directHttpRequest({
      url: `${origin}/api/v1/attention/settings_get`,
      method: "POST",
      headers,
      body: "{}",
      timeoutMs,
      pinnedSha256,
    });
    if (settingsRes.statusCode < 200 || settingsRes.statusCode >= 300) {
      return null;
    }
    const settingsData = JSON.parse(settingsRes.body) as {
      status?: string;
      result?: { enabled?: boolean };
    };
    if (settingsData.status !== "ok" || settingsData.result?.enabled !== true) {
      return null;
    }

    const summaryRes = await directHttpRequest({
      url: `${origin}/api/v1/attention/summary`,
      method: "POST",
      headers,
      body: "{}",
      timeoutMs,
      pinnedSha256,
    });
    if (summaryRes.statusCode < 200 || summaryRes.statusCode >= 300) {
      return null;
    }
    const summaryData = JSON.parse(summaryRes.body) as {
      status?: string;
      result?: { total?: number };
    };
    if (summaryData.status !== "ok" || typeof summaryData.result?.total !== "number") {
      return null;
    }
    return summaryData.result.total;
  } catch {
    return null;
  }
}

export async function replyToGate(
  params: ServerAuthParams & {
    taskId: string;
    step: string;
    text: string;
    agendaItemId?: string | null;
    option?: string | null;
  },
): Promise<{ delivered?: string }> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 8000 } = params;
  const trimmed = params.text.trim();
  if (!trimmed) {
    throw new Error("Gate reply must not be empty");
  }
  const origin = new URL(baseUrl).origin;
  const body: Record<string, string> = {
    task_id: params.taskId,
    gate: params.step,
    text: trimmed,
  };
  if (params.agendaItemId && params.option) {
    body.agenda_item = params.agendaItemId;
    body.option = params.option;
  }
  const res = await directHttpRequest({
    url: `${origin}/api/v1/ops/gates/reply`,
    method: "POST",
    headers: buildAuthHeaders(bearerToken, cookieHeader),
    body: JSON.stringify(body),
    timeoutMs,
    pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Gate reply failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    result?: { delivered?: string };
    error?: { message?: string };
  };
  if (parsed.status !== "ok") {
    throw new Error(parsed.error?.message || "Server rejected gate reply");
  }
  return { delivered: parsed.result?.delivered };
}

export async function fetchOperatorChatTargets(
  params: ServerAuthParams,
): Promise<OperatorChatTargetItem[]> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 4000 } = params;
  const origin = new URL(baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/operator_chat/targets`,
    method: "POST",
    headers: buildAuthHeaders(bearerToken, cookieHeader),
    body: "{}",
    timeoutMs,
    pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Failed to fetch chat targets (HTTP ${res.statusCode})`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    result?: {
      targets?: Array<{
        kind?: string;
        id?: string;
        task_id?: string;
        name?: string;
        status?: string;
        requirement?: string;
        can_send?: boolean;
      }>;
    };
  };
  if (parsed.status !== "ok" || !Array.isArray(parsed.result?.targets)) {
    return [];
  }

  const out: OperatorChatTargetItem[] = [];
  for (const raw of parsed.result.targets) {
    if (!raw || raw.can_send !== true) continue;
    if (raw.kind === "manager" && typeof raw.id === "string" && raw.id) {
      out.push({
        kind: "manager",
        id: raw.id,
        name:
          typeof raw.name === "string" && raw.name.trim()
            ? raw.name.trim()
            : raw.id === "manager"
              ? "Manager"
              : raw.id,
        canSend: true,
      });
    } else if (
      raw.kind === "planner" &&
      typeof raw.id === "string" &&
      typeof raw.task_id === "string" &&
      raw.task_id
    ) {
      out.push({
        kind: "planner",
        id: raw.id,
        taskId: raw.task_id,
        name: typeof raw.name === "string" && raw.name.trim() ? raw.name.trim() : raw.task_id,
        status: typeof raw.status === "string" ? raw.status : undefined,
        requirement: typeof raw.requirement === "string" ? raw.requirement : undefined,
        canSend: true,
      });
    }
  }
  return out;
}

export async function fetchTargetRecentMessages(
  params: ServerAuthParams & { target: QuickAskTargetRef; limit?: number },
): Promise<{ sessionId: string | null; messages: ChatMessagePreview[] }> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 4000, target, limit = 3 } = params;
  const origin = new URL(baseUrl).origin;
  const headers = buildAuthHeaders(bearerToken, cookieHeader);

  let sessionId: string | null = null;
  let managerId: string | undefined;

  if (target.kind === "manager") {
    managerId = target.id && target.id !== "manager" ? target.id : undefined;
    try {
      const sessionsRes = await directHttpRequest({
        url: `${origin}/api/v1/operator_chat/sessions`,
        method: "POST",
        headers,
        body: JSON.stringify(managerId ? { manager: managerId } : {}),
        timeoutMs,
        pinnedSha256,
      });
      if (sessionsRes.statusCode >= 200 && sessionsRes.statusCode < 300) {
        const parsed = JSON.parse(sessionsRes.body) as {
          status?: string;
          result?: { sessions?: Array<{ session_id?: string }> };
        };
        const first = parsed.result?.sessions?.[0];
        if (typeof first?.session_id === "string" && first.session_id) {
          sessionId = first.session_id;
        }
      }
    } catch {
      return { sessionId: null, messages: [] };
    }
  } else if (target.kind === "planner" && target.taskId) {
    sessionId = `planner-${target.taskId}`;
  } else if (target.kind === "task" && target.taskId) {
    sessionId = `task-chat:${target.taskId}`;
  } else if (target.kind === "live_worker" && target.dispatchId) {
    sessionId = `worker-chat:${target.dispatchId}`;
  } else if (target.kind === "specialist" && target.sessionId) {
    sessionId = target.sessionId;
  }

  if (!sessionId) {
    return { sessionId: null, messages: [] };
  }

  try {
    const msgRes = await directHttpRequest({
      url: `${origin}/api/v1/operator_chat/messages`,
      method: "POST",
      headers,
      body: JSON.stringify({
        session_id: sessionId,
        limit,
        ...(managerId ? { manager: managerId } : {}),
      }),
      timeoutMs,
      pinnedSha256,
    });
    if (msgRes.statusCode < 200 || msgRes.statusCode >= 300) {
      return { sessionId, messages: [] };
    }
    const parsed = JSON.parse(msgRes.body) as {
      status?: string;
      result?: {
        messages?: Array<{
          message_id?: string;
          role?: string;
          content?: string;
          created_at?: string;
        }>;
      };
    };
    const rawList = Array.isArray(parsed.result?.messages) ? parsed.result!.messages : [];
    const messages: ChatMessagePreview[] = rawList
      .slice(-limit)
      .filter((m) => m && typeof m.content === "string")
      .map((m) => ({
        messageId: typeof m.message_id === "string" ? m.message_id : "",
        role: typeof m.role === "string" ? m.role : "assistant",
        content: m.content ?? "",
        createdAt: typeof m.created_at === "string" ? m.created_at : "",
      }));
    return { sessionId, messages };
  } catch {
    return { sessionId, messages: [] };
  }
}

export async function createDirectTask(
  params: ServerAuthParams & { requirement: string; projectId?: string | null },
): Promise<{ taskId: string; projectId: string; status: string }> {
  const { baseUrl, bearerToken, cookieHeader, pinnedSha256, timeoutMs = 8000 } = params;
  const requirement = params.requirement.trim();
  if (!requirement) {
    throw new Error("Task requirement must not be empty");
  }
  const origin = new URL(baseUrl).origin;
  const headers = buildAuthHeaders(bearerToken, cookieHeader);

  let projectId = params.projectId?.trim() || "";
  if (!projectId) {
    const projRes = await directHttpRequest({
      url: `${origin}/api/v1/project_admin/list`,
      method: "POST",
      headers,
      body: "{}",
      timeoutMs,
      pinnedSha256,
    });
    if (projRes.statusCode < 200 || projRes.statusCode >= 300) {
      throw new Error(`Failed to resolve project list (HTTP ${projRes.statusCode})`);
    }
    const projData = JSON.parse(projRes.body) as {
      status?: string;
      result?: { projects?: Array<{ project_id?: string }> };
    };
    const first = projData.result?.projects?.[0];
    if (!first?.project_id) {
      throw new Error("No Looper project exists yet; create a project in Looper first");
    }
    projectId = first.project_id;
  }

  const res = await directHttpRequest({
    url: `${origin}/api/v1/tasks/create`,
    method: "POST",
    headers,
    body: JSON.stringify({ project_id: projectId, requirement }),
    timeoutMs,
    pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Task creation failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    result?: { task_id?: string; project_id?: string; status?: string };
    error?: { message?: string };
    impact?: string;
  };
  if (parsed.status === "needs_confirmation") {
    throw new Error(parsed.impact || "Task creation requires confirmation in Looper");
  }
  if (parsed.status !== "ok" || !parsed.result?.task_id) {
    throw new Error(parsed.error?.message || "Server rejected task creation");
  }
  return {
    taskId: parsed.result.task_id,
    projectId: parsed.result.project_id || projectId,
    status: parsed.result.status || "ready",
  };
}

export async function sendQuickAskMessage(params: {
  baseUrl: string;
  text: string;
  target?: QuickAskTargetRef;
  sessionId?: string | null;
  delivery?: "steer" | "queue";
  attachments?: QuickAskAttachmentPayload[];
  bearerToken?: string | null;
  cookieHeader?: string | null;
  pinnedSha256?: string | null;
}): Promise<{ messageId?: string; sessionId?: string; correlationId?: string }> {
  const {
    baseUrl,
    text,
    target,
    sessionId,
    delivery,
    attachments,
    bearerToken,
    cookieHeader,
    pinnedSha256,
  } = params;
  const trimmed = text.trim();
  if (!trimmed) {
    throw new Error("Quick-Ask prompt must not be empty");
  }
  const origin = new URL(baseUrl).origin;
  let targetPayload: Record<string, string>;
  if (!target || target.kind === "manager") {
    targetPayload =
      target?.id && target.id !== "manager"
        ? { kind: "manager", id: target.id }
        : { kind: "manager" };
  } else if (target.kind === "planner" && target.taskId) {
    targetPayload = { kind: "planner", task_id: target.taskId };
  } else if (target.kind === "task" && target.taskId) {
    targetPayload = { kind: "task", task_id: target.taskId };
  } else if (target.kind === "live_worker" && target.dispatchId?.trim()) {
    targetPayload = { kind: "live_worker", dispatch_id: target.dispatchId.trim() };
  } else if (target.kind === "specialist" && target.specialistId?.trim()) {
    const cleanProject =
      typeof target.projectId === "string" && target.projectId.trim()
        ? target.projectId.trim()
        : "";
    targetPayload = cleanProject
      ? { kind: "specialist", specialist_id: target.specialistId.trim(), project_id: cleanProject }
      : { kind: "specialist", specialist_id: target.specialistId.trim() };
  } else {
    targetPayload = { kind: "manager" };
  }

  const payload: Record<string, unknown> = {
    text: trimmed,
    target: targetPayload,
  };
  if (sessionId && targetPayload.kind === "manager") {
    payload.session_id = sessionId;
  }
  if (delivery === "steer" || delivery === "queue") {
    payload.delivery = delivery;
  }
  if (attachments && attachments.length > 0 && targetPayload.kind === "manager") {
    payload.attachments = attachments;
  }

  const res = await directHttpRequest({
    url: `${origin}/api/v1/operator_chat/send`,
    method: "POST",
    headers: buildAuthHeaders(bearerToken, cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: 8000,
    pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Quick-Ask failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    result?: { message_id?: string; session_id?: string; correlation_id?: string };
    error?: { message?: string };
  };
  if (parsed.status !== "ok") {
    throw new Error(parsed.error?.message || "Server rejected Quick-Ask request");
  }
  return {
    messageId: parsed.result?.message_id,
    sessionId: parsed.result?.session_id,
    correlationId: parsed.result?.correlation_id,
  };
}
