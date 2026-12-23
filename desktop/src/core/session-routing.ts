import { type ServerAuthParams, directHttpRequest } from "./local-auth";
import { formatBotDisplayName } from "./fleet-pulse";

export type SessionRouteState = "proposed" | "routed" | "rerouted" | "recalled" | "needs_you";
export type SessionRouteKind =
  | "auto_route"
  | "transfer"
  | "consult"
  | "manual_reroute"
  | "reassigned"
  | "recalled";

export interface SessionRouteEventItem {
  id: string;
  sourceBotId: string;
  sourceSessionKey: string;
  fromBotId: string;
  toBotId: string;
  targetSessionKey: string;
  targetMode: "existing_session" | "new_session";
  routeKind: SessionRouteKind;
  confidence: number | null;
  hopDepth: number;
  projectId: string | null;
  subject: string;
  brief: string;
  handoffSummary: string | null;
  state: SessionRouteState;
  reroutedToEventId: string | null;
  correlationId: string | null;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface QuickAskBotSessionItem {
  botId: string;
  botName: string;
  sessionKey: string;
  chatSessionId: string;
  kind: string;
  channel: string;
  title: string;
  projectId: string | null;
  projectName: string | null;
  runtimeState: "working" | "needs_you" | "idle";
  status: "working" | "needs_you" | "idle" | "archived";
  legacyTaskId: string | null;
  taskStatus: string | null;
  primaryWorkDir: string | null;
  worktreePath: string | null;
  activeWorkerCount: number;
  totalWorkerCount: number;
  lastActiveAt: string | null;
}

export interface BotSessionsListResult {
  supported: boolean;
  items: QuickAskBotSessionItem[];
}

export interface SessionRoutingEventsResult {
  supported: boolean;
  events: SessionRouteEventItem[];
}

export interface ReassignBotResult {
  session: Record<string, unknown>;
  routeEvent: SessionRouteEventItem;
  chatSessionId: string;
  handoffBrief: string;
  learningTag: string;
}

export interface RerouteSessionResult {
  originalEvent: SessionRouteEventItem;
  newEvent: SessionRouteEventItem;
  targetSession: Record<string, unknown>;
  stoppedPrevious: boolean;
  learningTag: string;
}

export interface CreatedManagerSessionResult {
  key: string;
  kind: string;
  name: string;
  sessionId: string;
  managerId: string;
  state: "active" | "archived";
  createdAt: string | null;
}

export interface QuickAskBotOption {
  id: string;
  name: string;
}

export interface RouteCorrectionResolution {
  mode: "reroute" | "reassign" | "none";
  canCorrect: boolean;
  activeEvent: SessionRouteEventItem | null;
  currentBotId: string;
  currentSessionKey: string | null;
  candidateBots: QuickAskBotOption[];
}

export interface BotMemoryRouteOptions {
  botId?: string | null;
  tab?: string | null;
  docKey?: string | null;
}

function asNonEmptyString(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function toNonNegativeInt(raw: unknown): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0 ? Math.floor(raw) : 0;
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

function normalizeRouteState(raw: unknown): SessionRouteState {
  switch (raw) {
    case "proposed":
    case "routed":
    case "rerouted":
    case "recalled":
    case "needs_you":
      return raw;
    default:
      return "routed";
  }
}

function normalizeRouteKind(raw: unknown): SessionRouteKind {
  switch (raw) {
    case "auto_route":
    case "transfer":
    case "consult":
    case "manual_reroute":
    case "reassigned":
    case "recalled":
      return raw;
    default:
      return "auto_route";
  }
}

export function parseRouteEvent(raw: unknown): SessionRouteEventItem | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const id = asNonEmptyString(r.id);
  const toBotId = asNonEmptyString(r.to_bot_id);
  const targetSessionKey = asNonEmptyString(r.target_session_key);
  if (!id || !toBotId || !targetSessionKey) return null;

  return {
    id,
    sourceBotId: asNonEmptyString(r.source_bot_id) ?? "manager",
    sourceSessionKey: asNonEmptyString(r.source_session_key) ?? "main",
    fromBotId: asNonEmptyString(r.from_bot_id) ?? "manager",
    toBotId,
    targetSessionKey,
    targetMode: r.target_mode === "new_session" ? "new_session" : "existing_session",
    routeKind: normalizeRouteKind(r.route_kind),
    confidence:
      typeof r.confidence === "number" && Number.isFinite(r.confidence) ? r.confidence : null,
    hopDepth: toNonNegativeInt(r.hop_depth),
    projectId: asNonEmptyString(r.project_id),
    subject: typeof r.subject === "string" ? r.subject : "",
    brief: typeof r.brief === "string" ? r.brief : "",
    handoffSummary: asNonEmptyString(r.handoff_summary),
    state: normalizeRouteState(r.state),
    reroutedToEventId: asNonEmptyString(r.rerouted_to_event_id),
    correlationId: asNonEmptyString(r.correlation_id),
    createdAt: asNonEmptyString(r.created_at),
    updatedAt: asNonEmptyString(r.updated_at),
  };
}

export function parseBotSessionsListResponse(rawBody: string): QuickAskBotSessionItem[] {
  try {
    const parsed = JSON.parse(rawBody) as {
      status?: string;
      result?: { items?: Array<Record<string, unknown>> };
    };
    if (parsed.status !== "ok" || !Array.isArray(parsed.result?.items)) {
      return [];
    }
    const out: QuickAskBotSessionItem[] = [];
    for (const s of parsed.result.items) {
      if (!s || typeof s !== "object") continue;
      const botId = asNonEmptyString(s.bot_id) ?? "manager";
      const sessionKey = asNonEmptyString(s.session_key);
      if (!sessionKey) continue;
      const runtimeState =
        s.runtime_state === "working" || s.runtime_state === "needs_you"
          ? s.runtime_state
          : "idle";
      const status =
        s.status === "working" || s.status === "needs_you" || s.status === "archived"
          ? s.status
          : "idle";
      out.push({
        botId,
        botName: asNonEmptyString(s.bot_name) ?? botId,
        sessionKey,
        chatSessionId: asNonEmptyString(s.chat_session_id) ?? sessionKey,
        kind: asNonEmptyString(s.kind) ?? "workspace",
        channel: asNonEmptyString(s.channel) ?? "web",
        title: asNonEmptyString(s.title) ?? sessionKey,
        projectId: asNonEmptyString(s.project_id),
        projectName: asNonEmptyString(s.project_name),
        runtimeState,
        status,
        legacyTaskId: asNonEmptyString(s.legacy_task_id),
        taskStatus: asNonEmptyString(s.task_status),
        primaryWorkDir: asNonEmptyString(s.primary_work_dir),
        worktreePath: asNonEmptyString(s.worktree_path),
        activeWorkerCount: toNonNegativeInt(s.active_worker_count),
        totalWorkerCount: toNonNegativeInt(s.total_worker_count),
        lastActiveAt: asNonEmptyString(s.last_active_at),
      });
    }
    return out;
  } catch {
    return [];
  }
}

/**
 * List active Bot Sessions via `POST /api/v1/sessions/list`.
 * Gracefully degrades with `{ supported: false, items: [] }` on 404.
 */
export async function fetchBotSessionsForQuickAsk(
  params: ServerAuthParams & { botId?: string; limit?: number },
): Promise<BotSessionsListResult> {
  const origin = new URL(params.baseUrl).origin;
  const payload: Record<string, unknown> = {
    lifecycle_state: "active",
    limit: Math.max(1, Math.min(Math.floor(params.limit ?? 30), 100)),
  };
  if (params.botId && params.botId.trim()) {
    payload.bot_id = params.botId.trim();
  }
  const res = await directHttpRequest({
    url: `${origin}/api/v1/sessions/list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 4000,
    pinnedSha256: params.pinnedSha256,
  });
  if (res.statusCode === 404) {
    return { supported: false, items: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Failed to fetch bot sessions (HTTP ${res.statusCode})`);
  }
  return {
    supported: true,
    items: parseBotSessionsListResponse(res.body),
  };
}

/**
 * Create a named operator session via `POST /api/v1/manager_sessions/create`.
 * Matches the closed backend schema `{ name, profile_id?, manager_id? }`.
 */
export async function createQuickAskManagerSession(
  params: ServerAuthParams & {
    name: string;
    managerId?: string;
    profileId?: string | null;
  },
): Promise<CreatedManagerSessionResult> {
  const cleanName = params.name.trim();
  if (!cleanName) {
    throw new Error("Session name is required");
  }
  const cleanManagerId = params.managerId?.trim() || "manager";
  const body: Record<string, unknown> = { name: cleanName };
  if (cleanManagerId !== "manager") {
    body.manager_id = cleanManagerId;
  }
  if (params.profileId && params.profileId.trim()) {
    body.profile_id = params.profileId.trim();
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/manager_sessions/create`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(body),
    timeoutMs: params.timeoutMs ?? 6000,
    pinnedSha256: params.pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Create session failed (HTTP ${res.statusCode}): ${res.body.slice(0, 200)}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: Record<string, unknown>;
  };
  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected session creation");
  }
  const r = parsed.result;
  const sessionId = asNonEmptyString(r.session_id);
  const key = asNonEmptyString(r.key);
  if (!sessionId || !key) {
    throw new Error("Server returned incomplete session metadata");
  }
  return {
    key,
    kind: asNonEmptyString(r.kind) ?? "operator",
    name: asNonEmptyString(r.name) ?? cleanName,
    sessionId,
    managerId: cleanManagerId,
    state: r.state === "archived" ? "archived" : "active",
    createdAt: asNonEmptyString(r.created_at),
  };
}

/**
 * List session routing events via `POST /api/v1/session_routing/events_list`.
 * Gracefully degrades with `{ supported: false, events: [] }` on 404.
 */
export async function fetchSessionRoutingEvents(
  params: ServerAuthParams & {
    botId?: string;
    sessionKey?: string;
    state?: SessionRouteState;
    limit?: number;
  },
): Promise<SessionRoutingEventsResult> {
  const origin = new URL(params.baseUrl).origin;
  const payload: Record<string, unknown> = {
    limit: Math.max(1, Math.min(Math.floor(params.limit ?? 15), 100)),
  };
  if (params.botId && params.botId.trim()) {
    payload.bot_id = params.botId.trim();
  }
  if (params.sessionKey && params.sessionKey.trim()) {
    payload.session_key = params.sessionKey.trim();
  }
  if (params.state) {
    payload.state = params.state;
  }

  const res = await directHttpRequest({
    url: `${origin}/api/v1/session_routing/events_list`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 4000,
    pinnedSha256: params.pinnedSha256,
  });
  if (res.statusCode === 404) {
    return { supported: false, events: [] };
  }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Failed to fetch routing events (HTTP ${res.statusCode})`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    result?: { events?: unknown[] };
  };
  if (parsed.status !== "ok" || !Array.isArray(parsed.result?.events)) {
    return { supported: true, events: [] };
  }
  const events: SessionRouteEventItem[] = [];
  for (const row of parsed.result.events) {
    const ev = parseRouteEvent(row);
    if (ev) events.push(ev);
  }
  return { supported: true, events };
}

/**
 * Transfer a live Bot Session to another Bot via `POST /api/v1/session_routing/reassign_bot`.
 */
export async function reassignSessionBot(
  params: ServerAuthParams & {
    fromBotId: string;
    sessionKey: string;
    toBotId: string;
    handoffSummary?: string;
  },
): Promise<ReassignBotResult> {
  const fromBotId = params.fromBotId.trim();
  const sessionKey = params.sessionKey.trim();
  const toBotId = params.toBotId.trim();
  if (!fromBotId || !sessionKey || !toBotId) {
    throw new Error("fromBotId, sessionKey, and toBotId are required");
  }
  if (fromBotId === toBotId) {
    throw new Error("Target Bot must differ from the current Bot");
  }
  const payload: Record<string, unknown> = {
    from_bot_id: fromBotId,
    session_key: sessionKey,
    to_bot_id: toBotId,
  };
  if (params.handoffSummary && params.handoffSummary.trim()) {
    payload.handoff_summary = params.handoffSummary.trim().slice(0, 4000);
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/session_routing/reassign_bot`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    let detail = res.body.slice(0, 200);
    try {
      const errParsed = JSON.parse(res.body) as { error?: { message?: string } };
      if (errParsed.error?.message) detail = errParsed.error.message;
    } catch {
      // keep raw snippet
    }
    throw new Error(`Reassign bot failed (HTTP ${res.statusCode}): ${detail}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      session?: Record<string, unknown>;
      route_event?: unknown;
      chat_session_id?: string;
      handoff_brief?: string;
      learning_tag?: string;
    };
  };
  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected bot reassignment");
  }
  const routeEvent = parseRouteEvent(parsed.result.route_event);
  if (!routeEvent) {
    throw new Error("Server returned invalid route_event payload");
  }
  return {
    session: parsed.result.session ?? {},
    routeEvent,
    chatSessionId: asNonEmptyString(parsed.result.chat_session_id) ?? "",
    handoffBrief: typeof parsed.result.handoff_brief === "string" ? parsed.result.handoff_brief : "",
    learningTag: asNonEmptyString(parsed.result.learning_tag) ?? "",
  };
}

/**
 * Reroute an existing routing event via `POST /api/v1/session_routing/reroute`.
 */
export async function rerouteSessionEvent(
  params: ServerAuthParams & {
    eventId: string;
    toBotId: string;
    targetSessionKey?: string;
    projectId?: string | null;
    handoffSummary?: string;
  },
): Promise<RerouteSessionResult> {
  const eventId = params.eventId.trim();
  const toBotId = params.toBotId.trim();
  if (!eventId || !toBotId) {
    throw new Error("eventId and toBotId are required");
  }
  const payload: Record<string, unknown> = {
    event_id: eventId,
    to_bot_id: toBotId,
  };
  if (params.targetSessionKey && params.targetSessionKey.trim()) {
    payload.target_session_key = params.targetSessionKey.trim();
  }
  if (params.projectId !== undefined) {
    payload.project_id = params.projectId;
  }
  if (params.handoffSummary && params.handoffSummary.trim()) {
    payload.handoff_summary = params.handoffSummary.trim().slice(0, 4000);
  }

  const origin = new URL(params.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/session_routing/reroute`,
    method: "POST",
    headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
    body: JSON.stringify(payload),
    timeoutMs: params.timeoutMs ?? 8000,
    pinnedSha256: params.pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    let detail = res.body.slice(0, 200);
    try {
      const errParsed = JSON.parse(res.body) as { error?: { message?: string } };
      if (errParsed.error?.message) detail = errParsed.error.message;
    } catch {
      // keep raw snippet
    }
    throw new Error(`Reroute failed (HTTP ${res.statusCode}): ${detail}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
    result?: {
      original_event?: unknown;
      new_event?: unknown;
      target_session?: Record<string, unknown>;
      stopped_previous?: boolean;
      learning_tag?: string;
    };
  };
  if (parsed.status !== "ok" || !parsed.result) {
    throw new Error(parsed.error?.message || "Server rejected reroute");
  }
  const originalEvent = parseRouteEvent(parsed.result.original_event);
  const newEvent = parseRouteEvent(parsed.result.new_event);
  if (!originalEvent || !newEvent) {
    throw new Error("Server returned invalid reroute event payload");
  }
  return {
    originalEvent,
    newEvent,
    targetSession: parsed.result.target_session ?? {},
    stoppedPrevious: Boolean(parsed.result.stopped_previous),
    learningTag: asNonEmptyString(parsed.result.learning_tag) ?? "",
  };
}

/**
 * Pure helper: format unified Bot label for Quick Ask (`秘书` / `Secretary` for default manager,
 * actual Bot name directly for peer Bots).
 */
export function buildQuickAskBotLabel(
  botId: string,
  rawName: string | null | undefined,
  locale: "zh" | "en" = "en",
): string {
  return formatBotDisplayName(botId, rawName, locale);
}

/**
 * Pure helper: filter and sort active sessions for a chosen Bot.
 */
export function filterSessionsForBot<
  T extends {
    botId?: string;
    managerId?: string;
    runtimeState?: string;
    status?: string;
    lastActiveAt?: string | null;
  },
>(sessions: readonly T[], botId: string): T[] {
  const targetBot = botId.trim() || "manager";
  const rank = (s: T): number => {
    if (s.runtimeState === "needs_you") return 0;
    if (s.runtimeState === "working") return 1;
    return 2;
  };
  return sessions
    .filter((s) => (s.botId || s.managerId || "manager") === targetBot && s.status !== "archived")
    .sort((a, b) => {
      const ra = rank(a);
      const rb = rank(b);
      if (ra !== rb) return ra - rb;
      return (b.lastActiveAt || "").localeCompare(a.lastActiveAt || "");
    });
}

/**
 * Pure helper: resolve whether Quick Ask should offer 1-click `reroute` (an active route event
 * exists for this session) or `reassign` (direct Bot ownership transfer of an active session).
 */
export function resolveQuickAskRouteCorrectionMode(input: {
  botId: string;
  sessionKey: string | null | undefined;
  bots: readonly QuickAskBotOption[];
  events: readonly SessionRouteEventItem[];
}): RouteCorrectionResolution {
  const currentBotId = input.botId.trim() || "manager";
  const currentSessionKey = asNonEmptyString(input.sessionKey);

  const reroutableEvent =
    input.events.find((ev) => {
      if (ev.state !== "routed" && ev.state !== "proposed" && ev.state !== "needs_you") {
        return false;
      }
      if (!currentSessionKey) return true;
      return (
        (ev.toBotId === currentBotId && ev.targetSessionKey === currentSessionKey) ||
        (ev.sourceBotId === currentBotId && ev.sourceSessionKey === currentSessionKey)
      );
    }) ?? null;

  if (reroutableEvent) {
    const excludeBot = reroutableEvent.toBotId;
    const candidateBots = input.bots.filter((b) => b.id !== excludeBot);
    return {
      mode: candidateBots.length > 0 ? "reroute" : "none",
      canCorrect: candidateBots.length > 0,
      activeEvent: reroutableEvent,
      currentBotId: excludeBot,
      currentSessionKey: reroutableEvent.targetSessionKey,
      candidateBots,
    };
  }

  const candidateBots = input.bots.filter((b) => b.id !== currentBotId);
  if (currentSessionKey && currentSessionKey !== "main" && candidateBots.length > 0) {
    return {
      mode: "reassign",
      canCorrect: true,
      activeEvent: null,
      currentBotId,
      currentSessionKey,
      candidateBots,
    };
  }

  return {
    mode: "none",
    canCorrect: false,
    activeEvent: null,
    currentBotId,
    currentSessionKey,
    candidateBots,
  };
}

/**
 * Pure helper: build the `#employee` Studio hash route targeting a Bot's operational
 * memory panel. Mirrors `DigitalEmployeeHubPage` query parsing (`?manager=<botId>` for
 * peer Bots; default `"manager"` omits `manager`) and defaults `tab` to `"memory"`.
 */
export function buildBotMemoryRouteHash(options: BotMemoryRouteOptions = {}): string {
  const parts: string[] = [];
  const cleanBotId = asNonEmptyString(options.botId);
  if (cleanBotId && cleanBotId !== "manager") {
    parts.push(`manager=${encodeURIComponent(cleanBotId)}`);
  }
  const cleanTab = options.tab === undefined ? "memory" : asNonEmptyString(options.tab);
  if (cleanTab) {
    parts.push(`tab=${encodeURIComponent(cleanTab)}`);
  }
  const cleanDocKey = asNonEmptyString(options.docKey);
  if (cleanDocKey) {
    parts.push(`doc=${encodeURIComponent(cleanDocKey)}`);
  }
  return parts.length > 0 ? `#employee?${parts.join("&")}` : "#employee";
}

/**
 * Pure helper: build a validated same-origin HTTP(S) URL for opening a Bot's Memory
 * Studio panel from desktop tray, popover, or deep-link flows. Returns `null` for
 * invalid or non-HTTP(S) base URLs.
 */
export function buildBotMemoryStudioUrl(
  baseUrl: string,
  options: BotMemoryRouteOptions = {},
): string | null {
  const cleanBase = asNonEmptyString(baseUrl);
  if (!cleanBase) return null;
  let parsed: URL;
  try {
    parsed = new URL(cleanBase);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return null;
  }
  const pathname = parsed.pathname || "/";
  return `${parsed.origin}${pathname}${buildBotMemoryRouteHash(options)}`;
}
