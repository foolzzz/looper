import { type ServerAuthParams, directHttpRequest } from "./local-auth";

export type FleetActivityKind = "tool" | "thinking" | "assistant" | "room" | "idle" | null;

export interface FleetPulseSummary {
  workingSessions: number;
  activeWorkers: number;
  needsYouSessions: number;
  waitingGates: number;
}

export interface FleetPulseSessionItem {
  botId: string;
  botName: string;
  sessionKey: string;
  chatSessionId: string;
  kind: string;
  title: string;
  projectId: string | null;
  projectName: string | null;
  runtimeState: "working" | "needs_you" | "idle";
  status: "working" | "needs_you" | "idle" | "archived";
  legacyTaskId: string | null;
  waitingGates: number;
  activeWorkerCount: number;
  totalWorkerCount: number;
  lastActiveAt: string | null;
}

export interface FleetPulseWorkerItem {
  dispatchId: string;
  taskId: string | null;
  managerId: string;
  botName: string;
  coordinatorSessionKey: string | null;
  chatSessionId: string | null;
  seatKey: string;
  roleKind: "work" | "review";
  roleKey: string;
  title: string;
  state: "starting" | "working" | "idle" | "stopping" | "released" | "failed";
  workDir: string;
  worktreeMode: "shared" | "worktree";
  projectId: string | null;
  currentActivity: string | null;
  currentActivityKind: FleetActivityKind;
  currentActivityStartedAt: string | null;
  updatedAt: string | null;
}

export interface FleetPulseSnapshot {
  serverTime: string;
  reachable: boolean;
  summary: FleetPulseSummary;
  activeSessions: FleetPulseSessionItem[];
  activeWorkers: FleetPulseWorkerItem[];
}

export interface FleetRealtimeEventInput {
  type: string;
  data: Record<string, unknown>;
}

export const DEFAULT_FLEET_COALESCE_MS = 250;

const WORKER_RANK: Record<string, number> = {
  working: 0,
  starting: 1,
  stopping: 2,
  idle: 3,
};

function toNonNegativeInt(raw: unknown): number {
  return typeof raw === "number" && Number.isFinite(raw) && raw >= 0 ? Math.floor(raw) : 0;
}

function asNonEmptyString(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : null;
}

export function condenseActivitySummary(raw: unknown, maxChars = 80): string | null {
  if (typeof raw !== "string") return null;
  const firstLine = raw
    .split(/\r?\n/)
    .map((line) => line.replace(/\s+/g, " ").trim())
    .find((line) => line.length > 0);
  if (!firstLine) return null;
  if (firstLine.length <= maxChars) return firstLine;
  return `${firstLine.slice(0, Math.max(1, maxChars - 1)).trimEnd()}…`;
}

function normalizeActivityKind(raw: unknown): FleetActivityKind {
  if (raw === "tool" || raw === "thinking" || raw === "assistant" || raw === "room" || raw === "idle") {
    return raw;
  }
  return null;
}

function normalizeWorkerState(raw: unknown): FleetPulseWorkerItem["state"] {
  if (
    raw === "starting" ||
    raw === "working" ||
    raw === "idle" ||
    raw === "stopping" ||
    raw === "released" ||
    raw === "failed"
  ) {
    return raw;
  }
  return "working";
}

export function buildWorkerRouteHash(
  worker: Pick<FleetPulseWorkerItem, "dispatchId" | "taskId" | "managerId" | "chatSessionId">,
): string {
  if (worker.taskId) {
    return `#work/task/${encodeURIComponent(worker.taskId)}/agent/${encodeURIComponent(`live-${worker.dispatchId}`)}`;
  }
  const botId = encodeURIComponent(worker.managerId || "manager");
  if (worker.chatSessionId) {
    return `#work/manager/${botId}/${encodeURIComponent(worker.chatSessionId)}`;
  }
  return `#work/manager/${botId}`;
}

export function buildSessionRouteHash(
  session: Pick<FleetPulseSessionItem, "botId" | "chatSessionId" | "legacyTaskId">,
): string {
  if (session.legacyTaskId) {
    return `#work/task/${encodeURIComponent(session.legacyTaskId)}`;
  }
  const botId = encodeURIComponent(session.botId || "manager");
  if (session.chatSessionId) {
    return `#work/manager/${botId}/${encodeURIComponent(session.chatSessionId)}`;
  }
  return `#work/manager/${botId}`;
}

export function formatFleetElapsed(startedAtIso: string | null | undefined, nowMs = Date.now()): string {
  if (!startedAtIso) return "";
  const parsed = Date.parse(startedAtIso);
  if (!Number.isFinite(parsed)) return "";
  const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000));
  if (diffSec < 60) return `${diffSec}s`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m`;
  return `${Math.floor(mins / 60)}h`;
}

export function createEmptyFleetSnapshot(reachable = false): FleetPulseSnapshot {
  return {
    serverTime: new Date().toISOString(),
    reachable,
    summary: {
      workingSessions: 0,
      activeWorkers: 0,
      needsYouSessions: 0,
      waitingGates: 0,
    },
    activeSessions: [],
    activeWorkers: [],
  };
}

function sortWorkers(workers: FleetPulseWorkerItem[]): FleetPulseWorkerItem[] {
  return [...workers].sort((a, b) => {
    const ra = WORKER_RANK[a.state] ?? 9;
    const rb = WORKER_RANK[b.state] ?? 9;
    if (ra !== rb) return ra - rb;
    return (b.updatedAt || "").localeCompare(a.updatedAt || "");
  });
}

function buildJsonAuthHeaders(
  bearerToken?: string | null,
  cookieHeader?: string | null,
): Record<string, string> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "application/json",
  };
  if (bearerToken && bearerToken.trim()) {
    headers.Authorization = `Bearer ${bearerToken.trim()}`;
  } else if (cookieHeader && cookieHeader.trim()) {
    headers.Cookie = cookieHeader.trim();
  }
  return headers;
}

export function parseFleetPulseResponse(rawBody: string): FleetPulseSnapshot | null {
  try {
    const parsed = JSON.parse(rawBody) as {
      status?: string;
      result?: {
        server_time?: string;
        summary?: {
          working_sessions?: number;
          active_workers?: number;
          needs_you_sessions?: number;
          waiting_gates?: number;
        };
        active_sessions?: Array<Record<string, unknown>>;
        active_workers?: Array<Record<string, unknown>>;
      };
    };
    if (parsed.status !== "ok" || !parsed.result || typeof parsed.result !== "object") {
      return null;
    }
    const r = parsed.result;
    const rawSessions = Array.isArray(r.active_sessions) ? r.active_sessions : [];
    const activeSessions: FleetPulseSessionItem[] = [];
    for (const s of rawSessions) {
      if (!s || typeof s !== "object") continue;
      const botId = asNonEmptyString(s.bot_id) ?? "manager";
      const sessionKey = asNonEmptyString(s.session_key);
      if (!sessionKey) continue;
      const runtimeState =
        s.runtime_state === "working" || s.runtime_state === "needs_you" ? s.runtime_state : "idle";
      const status =
        s.status === "working" || s.status === "needs_you" || s.status === "archived" ? s.status : "idle";
      activeSessions.push({
        botId,
        botName: asNonEmptyString(s.bot_name) ?? botId,
        sessionKey,
        chatSessionId: asNonEmptyString(s.chat_session_id) ?? "",
        kind: asNonEmptyString(s.kind) ?? "workspace",
        title: asNonEmptyString(s.title) ?? sessionKey,
        projectId: asNonEmptyString(s.project_id),
        projectName: asNonEmptyString(s.project_name),
        runtimeState,
        status,
        legacyTaskId: asNonEmptyString(s.legacy_task_id),
        waitingGates: toNonNegativeInt(s.waiting_gates),
        activeWorkerCount: toNonNegativeInt(s.active_worker_count),
        totalWorkerCount: toNonNegativeInt(s.total_worker_count),
        lastActiveAt: asNonEmptyString(s.last_active_at),
      });
    }

    const rawWorkers = Array.isArray(r.active_workers) ? r.active_workers : [];
    const activeWorkers: FleetPulseWorkerItem[] = [];
    for (const w of rawWorkers) {
      if (!w || typeof w !== "object") continue;
      const dispatchId = asNonEmptyString(w.dispatch_id);
      if (!dispatchId) continue;
      const managerId = asNonEmptyString(w.manager_id) ?? "manager";
      activeWorkers.push({
        dispatchId,
        taskId: asNonEmptyString(w.task_id),
        managerId,
        botName: asNonEmptyString(w.bot_name) ?? managerId,
        coordinatorSessionKey: asNonEmptyString(w.coordinator_session_key),
        chatSessionId: asNonEmptyString(w.chat_session_id),
        seatKey: asNonEmptyString(w.seat_key) ?? dispatchId,
        roleKind: w.role_kind === "review" ? "review" : "work",
        roleKey: asNonEmptyString(w.role_key) ?? "worker",
        title: asNonEmptyString(w.title) ?? asNonEmptyString(w.seat_key) ?? dispatchId,
        state: normalizeWorkerState(w.state),
        workDir: asNonEmptyString(w.work_dir) ?? "",
        worktreeMode: w.worktree_mode === "worktree" ? "worktree" : "shared",
        projectId: asNonEmptyString(w.project_id),
        currentActivity: condenseActivitySummary(w.current_activity),
        currentActivityKind: normalizeActivityKind(w.current_activity_kind),
        currentActivityStartedAt: asNonEmptyString(w.current_activity_started_at),
        updatedAt: asNonEmptyString(w.updated_at),
      });
    }

    const sortedWorkers = sortWorkers(activeWorkers);
    return {
      serverTime: asNonEmptyString(r.server_time) ?? new Date().toISOString(),
      reachable: true,
      summary: {
        workingSessions: toNonNegativeInt(r.summary?.working_sessions),
        activeWorkers: toNonNegativeInt(r.summary?.active_workers ?? sortedWorkers.length),
        needsYouSessions: toNonNegativeInt(r.summary?.needs_you_sessions),
        waitingGates: toNonNegativeInt(r.summary?.waiting_gates),
      },
      activeSessions,
      activeWorkers: sortedWorkers,
    };
  } catch {
    return null;
  }
}

export async function fetchFleetPulseSnapshot(
  params: ServerAuthParams & { limit?: number },
): Promise<FleetPulseSnapshot | null> {
  try {
    const origin = new URL(params.baseUrl).origin;
    const limit = Math.max(1, Math.min(Math.floor(params.limit ?? 30), 50));
    const res = await directHttpRequest({
      url: `${origin}/api/v1/fleet/pulse`,
      method: "POST",
      headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
      body: JSON.stringify({ limit }),
      timeoutMs: params.timeoutMs ?? 5000,
      pinnedSha256: params.pinnedSha256,
    });
    if (res.statusCode < 200 || res.statusCode >= 300) {
      return null;
    }
    return parseFleetPulseResponse(res.body);
  } catch {
    return null;
  }
}

export async function createWorkspaceSessionRoute(
  params: ServerAuthParams & { botId?: string },
): Promise<{ ok: boolean; hash: string }> {
  const botId = params.botId?.trim() || "manager";
  try {
    const origin = new URL(params.baseUrl).origin;
    const res = await directHttpRequest({
      url: `${origin}/api/v1/sessions/create`,
      method: "POST",
      headers: buildJsonAuthHeaders(params.bearerToken, params.cookieHeader),
      body: JSON.stringify({ bot_id: botId }),
      timeoutMs: params.timeoutMs ?? 5000,
      pinnedSha256: params.pinnedSha256,
    });
    if (res.statusCode >= 200 && res.statusCode < 300) {
      const parsed = JSON.parse(res.body) as {
        status?: string;
        result?: { session?: { bot_id?: string; chat_session_id?: string } };
      };
      const sess = parsed.status === "ok" ? parsed.result?.session : undefined;
      if (sess?.chat_session_id) {
        const b = encodeURIComponent(sess.bot_id || botId);
        return {
          ok: true,
          hash: `#work/manager/${b}/${encodeURIComponent(sess.chat_session_id)}`,
        };
      }
    }
  } catch {
    // Fall back to default workspace hash when server is older or unreachable.
  }
  return { ok: false, hash: `#work/manager/${encodeURIComponent(botId)}` };
}

export interface FleetPulseStoreOptions {
  coalesceMs?: number;
  onEmit?: (snapshot: FleetPulseSnapshot) => void;
}

/**
 * Main-process Fleet Pulse state machine with 250ms coalesce throttling so
 * high-frequency `live_worker.delta` events never spike Electron IPC traffic.
 */
export class FleetPulseStore {
  private snapshot: FleetPulseSnapshot = createEmptyFleetSnapshot(false);
  private readonly coalesceMs: number;
  private readonly onEmit?: (snapshot: FleetPulseSnapshot) => void;
  private flushTimer: NodeJS.Timeout | null = null;
  private dirty = false;

  constructor(options: FleetPulseStoreOptions = {}) {
    this.coalesceMs = Math.max(0, options.coalesceMs ?? DEFAULT_FLEET_COALESCE_MS);
    this.onEmit = options.onEmit;
  }

  getSnapshot(): FleetPulseSnapshot {
    return {
      ...this.snapshot,
      summary: { ...this.snapshot.summary },
      activeSessions: this.snapshot.activeSessions.map((s) => ({ ...s })),
      activeWorkers: this.snapshot.activeWorkers.map((w) => ({ ...w })),
    };
  }

  applySnapshot(next: FleetPulseSnapshot): void {
    this.clearTimer();
    this.dirty = false;
    this.snapshot = {
      ...next,
      activeWorkers: sortWorkers(next.activeWorkers),
      summary: {
        ...next.summary,
        activeWorkers: next.activeWorkers.length,
      },
    };
    this.emitNow();
  }

  setOffline(): void {
    this.clearTimer();
    this.dirty = false;
    this.snapshot = createEmptyFleetSnapshot(false);
    this.emitNow();
  }

  ingestEvent(ev: FleetRealtimeEventInput): { shouldResync: boolean } {
    if (!ev || typeof ev.type !== "string") {
      return { shouldResync: false };
    }
    if (ev.type === "gate.changed" || ev.type === "task.changed" || ev.type === "resync_required") {
      return { shouldResync: true };
    }
    if (ev.type === "live_worker.state") {
      this.applyWorkerStateEvent(ev.data || {});
      return { shouldResync: false };
    }
    if (ev.type === "live_worker.delta") {
      this.applyWorkerDeltaEvent(ev.data || {});
      return { shouldResync: false };
    }
    return { shouldResync: false };
  }

  flushPending(): void {
    if (!this.dirty) return;
    this.clearTimer();
    this.dirty = false;
    this.emitNow();
  }

  dispose(): void {
    this.clearTimer();
    this.dirty = false;
  }

  private applyWorkerStateEvent(data: Record<string, unknown>): void {
    const rawWorker =
      data.worker && typeof data.worker === "object"
        ? (data.worker as Record<string, unknown>)
        : null;
    const dispatchId = asNonEmptyString(data.dispatch_id) ?? asNonEmptyString(rawWorker?.dispatch_id);
    if (!dispatchId) return;

    const nextState = normalizeWorkerState(rawWorker?.state ?? data.state);
    const isTerminal = nextState === "released" || nextState === "failed";
    const ts = asNonEmptyString(data.ts) ?? new Date().toISOString();

    let nextWorkers: FleetPulseWorkerItem[];
    if (isTerminal) {
      nextWorkers = this.snapshot.activeWorkers.filter((w) => w.dispatchId !== dispatchId);
    } else {
      const existing = this.snapshot.activeWorkers.find((w) => w.dispatchId === dispatchId);
      if (existing) {
        const isIdle = nextState === "idle";
        nextWorkers = this.snapshot.activeWorkers.map((w) => {
          if (w.dispatchId !== dispatchId) return w;
          const act =
            rawWorker && "current_activity" in rawWorker
              ? condenseActivitySummary(rawWorker.current_activity)
              : isIdle
                ? null
                : w.currentActivity;
          const actKind =
            rawWorker && "current_activity_kind" in rawWorker
              ? normalizeActivityKind(rawWorker.current_activity_kind)
              : isIdle
                ? "idle"
                : w.currentActivityKind;
          const actStart =
            rawWorker && "current_activity_started_at" in rawWorker
              ? asNonEmptyString(rawWorker.current_activity_started_at)
              : isIdle
                ? null
                : w.currentActivityStartedAt;
          return {
            ...w,
            state: nextState,
            currentActivity: act,
            currentActivityKind: actKind,
            currentActivityStartedAt: actStart,
            updatedAt: ts,
          };
        });
      } else if (rawWorker) {
        const managerId = asNonEmptyString(rawWorker.manager_id) ?? "manager";
        nextWorkers = [
          {
            dispatchId,
            taskId: asNonEmptyString(rawWorker.task_id) ?? asNonEmptyString(data.task_id),
            managerId,
            botName: this.resolveBotName(managerId),
            coordinatorSessionKey: asNonEmptyString(rawWorker.coordinator_session_key),
            chatSessionId: asNonEmptyString(rawWorker.chat_session_id),
            seatKey: asNonEmptyString(rawWorker.seat_key) ?? asNonEmptyString(data.seat_key) ?? dispatchId,
            roleKind: rawWorker.role_kind === "review" ? "review" : "work",
            roleKey: asNonEmptyString(rawWorker.role_key) ?? "worker",
            title: asNonEmptyString(rawWorker.title) ?? asNonEmptyString(rawWorker.seat_key) ?? dispatchId,
            state: nextState,
            workDir: asNonEmptyString(rawWorker.work_dir) ?? "",
            worktreeMode: rawWorker.worktree_mode === "worktree" ? "worktree" : "shared",
            projectId: asNonEmptyString(rawWorker.project_id),
            currentActivity: condenseActivitySummary(rawWorker.current_activity),
            currentActivityKind: normalizeActivityKind(rawWorker.current_activity_kind),
            currentActivityStartedAt: asNonEmptyString(rawWorker.current_activity_started_at),
            updatedAt: ts,
          },
          ...this.snapshot.activeWorkers,
        ];
      } else {
        return;
      }
    }

    this.snapshot = {
      ...this.snapshot,
      reachable: true,
      serverTime: ts,
      activeWorkers: sortWorkers(nextWorkers),
      summary: {
        ...this.snapshot.summary,
        activeWorkers: nextWorkers.length,
      },
    };
    this.scheduleEmit();
  }

  private applyWorkerDeltaEvent(data: Record<string, unknown>): void {
    const dispatchId = asNonEmptyString(data.dispatch_id);
    if (!dispatchId) return;
    const rawKind = asNonEmptyString(data.kind);
    if (!rawKind) return;

    let actKind: FleetActivityKind = null;
    if (rawKind === "tool" || rawKind === "tool_start" || rawKind === "tool_end") {
      actKind = "tool";
    } else if (rawKind === "thinking") {
      actKind = "thinking";
    } else if (rawKind === "assistant") {
      actKind = "assistant";
    } else if (rawKind === "room") {
      actKind = "room";
    } else if (rawKind === "done" || rawKind === "error") {
      actKind = "idle";
    } else {
      return;
    }

    const meta =
      data.meta && typeof data.meta === "object" ? (data.meta as Record<string, unknown>) : null;
    const summary =
      actKind === "idle"
        ? null
        : condenseActivitySummary(meta?.label ?? data.text ?? meta?.name) ??
          (actKind === "thinking" ? "Thinking…" : null);
    const ts = asNonEmptyString(data.ts) ?? new Date().toISOString();

    let matched = false;
    const nextWorkers = this.snapshot.activeWorkers.map((w) => {
      if (w.dispatchId !== dispatchId) return w;
      matched = true;
      if (actKind === "idle") {
        return {
          ...w,
          currentActivity: null,
          currentActivityKind: "idle" as const,
          currentActivityStartedAt: null,
          updatedAt: ts,
        };
      }
      const keepStart =
        w.currentActivityKind === actKind &&
        (actKind !== "tool" || w.currentActivity === summary) &&
        Boolean(w.currentActivityStartedAt);
      return {
        ...w,
        state: w.state === "idle" ? ("working" as const) : w.state,
        currentActivity: summary ?? w.currentActivity,
        currentActivityKind: actKind,
        currentActivityStartedAt: keepStart ? w.currentActivityStartedAt : ts,
        updatedAt: ts,
      };
    });

    if (!matched) {
      // Synthesize a lightweight worker entry if delta arrived before state/poll.
      if (actKind === "idle") return;
      const seatKey = asNonEmptyString(data.seat_key) ?? dispatchId;
      const taskId = asNonEmptyString(data.task_id);
      nextWorkers.unshift({
        dispatchId,
        taskId: taskId === "*" ? null : taskId,
        managerId: "manager",
        botName: this.resolveBotName("manager"),
        coordinatorSessionKey: null,
        chatSessionId: null,
        seatKey,
        roleKind: "work",
        roleKey: "worker",
        title: seatKey,
        state: "working",
        workDir: "",
        worktreeMode: "shared",
        projectId: null,
        currentActivity: summary,
        currentActivityKind: actKind,
        currentActivityStartedAt: ts,
        updatedAt: ts,
      });
    }

    this.snapshot = {
      ...this.snapshot,
      reachable: true,
      serverTime: ts,
      activeWorkers: sortWorkers(nextWorkers),
      summary: {
        ...this.snapshot.summary,
        activeWorkers: nextWorkers.length,
      },
    };
    this.scheduleEmit();
  }

  private resolveBotName(managerId: string): string {
    const found = this.snapshot.activeSessions.find((s) => s.botId === managerId);
    if (found) return found.botName;
    const foundWorker = this.snapshot.activeWorkers.find((w) => w.managerId === managerId);
    if (foundWorker) return foundWorker.botName;
    return managerId;
  }

  private clearTimer(): void {
    if (this.flushTimer) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
  }

  private scheduleEmit(): void {
    this.dirty = true;
    if (this.coalesceMs === 0) {
      this.dirty = false;
      this.emitNow();
      return;
    }
    if (this.flushTimer) return;
    this.flushTimer = setTimeout(() => {
      this.flushTimer = null;
      if (!this.dirty) return;
      this.dirty = false;
      this.emitNow();
    }, this.coalesceMs);
  }

  private emitNow(): void {
    this.onEmit?.(this.getSnapshot());
  }
}
