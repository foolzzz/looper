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
  taskStatus: string | null;
  primaryWorkDir: string | null;
  worktreePath: string | null;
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
  parentDispatchId: string | null;
  treeDepth: number;
  currentActivity: string | null;
  currentActivityKind: FleetActivityKind;
  currentActivityStartedAt: string | null;
  updatedAt: string | null;
}

export interface FleetWorkerTreeNode {
  worker: FleetPulseWorkerItem;
  depth: number;
  children: FleetWorkerTreeNode[];
  resolvedWorkDir: string | null;
}

export interface FleetSessionTreeGroup {
  session: FleetPulseSessionItem | null;
  groupKey: string;
  botId: string;
  botName: string;
  title: string;
  projectId: string | null;
  projectName: string | null;
  runtimeState: "working" | "needs_you" | "idle";
  waitingGates: number;
  routeHash: string;
  resolvedWorkDir: string | null;
  lastActiveAt: string | null;
  workers: FleetWorkerTreeNode[];
  totalWorkers: number;
  workingWorkers: number;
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

export function buildUnifiedTaskRouteHash(
  taskId: string,
  options?: {
    pane?: "chat" | "diff" | "terminal" | "browser";
    inspector?: "workers" | "trace" | "collab";
  },
): string {
  const cleanId = typeof taskId === "string" ? taskId.trim() : "";
  if (!cleanId) return "#tasks";
  const params = new URLSearchParams();
  if (options?.pane) params.set("pane", options.pane);
  if (options?.inspector) params.set("inspector", options.inspector);
  const qs = params.toString();
  const base = `#tasks/${encodeURIComponent(cleanId)}`;
  return qs ? `${base}?${qs}` : base;
}

export function buildTaskTraceRouteHash(taskId: string): string {
  return buildUnifiedTaskRouteHash(taskId, { inspector: "trace" });
}

function toTreeDepth(raw: unknown): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) return 1;
  return Math.min(4, Math.max(1, Math.floor(raw)));
}

const DEFAULT_SECRETARY_ALIASES = new Set([
  "manager",
  "管家",
  "数字员工",
  "digital employee",
  "secretary",
  "秘书",
]);

/**
 * Unified Bot display name:
 * - Default coordinator (`botId === "manager"`) maps to "秘书" (zh) / "Secretary" (en)
 *   when no custom alias is set (or when legacy aliases like "Manager"/"管家"/"数字员工" appear).
 * - Peer Bots render their actual `botName` directly without role-prefix clutter.
 */
export function formatBotDisplayName(
  botId: string | null | undefined,
  botName: string | null | undefined,
  locale: "zh" | "en" = "en",
): string {
  const cleanId = typeof botId === "string" ? botId.trim() : "";
  const cleanName = typeof botName === "string" ? botName.trim() : "";
  if (
    cleanId === "manager" &&
    (!cleanName || DEFAULT_SECRETARY_ALIASES.has(cleanName.toLowerCase()))
  ) {
    return locale === "zh" ? "秘书" : "Secretary";
  }
  if (cleanName) return cleanName;
  if (cleanId === "manager") return locale === "zh" ? "秘书" : "Secretary";
  return cleanId || (locale === "zh" ? "秘书" : "Secretary");
}

/** Format a Worker seat key cleanly with `@` prefix (never double-prefixing). */
export function formatWorkerSeatLabel(seatKey: string | null | undefined): string {
  const clean = typeof seatKey === "string" ? seatKey.trim().replace(/^@+/, "") : "";
  return clean ? `@${clean}` : "@worker";
}

export function resolveSessionWorkDir(
  session: Pick<FleetPulseSessionItem, "worktreePath" | "primaryWorkDir"> | null | undefined,
  workers?: readonly Pick<FleetPulseWorkerItem, "workDir">[],
): string | null {
  const wt = asNonEmptyString(session?.worktreePath);
  if (wt) return wt;
  const primary = asNonEmptyString(session?.primaryWorkDir);
  if (primary) return primary;
  if (workers) {
    for (const w of workers) {
      const wd = asNonEmptyString(w.workDir);
      if (wd) return wd;
    }
  }
  return null;
}

export function resolveWorkerWorkDir(
  worker: Pick<FleetPulseWorkerItem, "workDir">,
  session?: Pick<FleetPulseSessionItem, "worktreePath" | "primaryWorkDir"> | null,
): string | null {
  const wd = asNonEmptyString(worker.workDir);
  if (wd) return wd;
  return resolveSessionWorkDir(session);
}

export function flattenWorkerTree(
  nodes: readonly FleetWorkerTreeNode[],
): Array<{ node: FleetWorkerTreeNode; depth: number }> {
  const out: Array<{ node: FleetWorkerTreeNode; depth: number }> = [];
  const visit = (list: readonly FleetWorkerTreeNode[]) => {
    for (const node of list) {
      out.push({ node, depth: node.depth });
      if (node.children.length > 0) {
        visit(node.children);
      }
    }
  };
  visit(nodes);
  return out;
}

function sessionGroupPriority(group: FleetSessionTreeGroup): number {
  if (group.runtimeState === "needs_you" || group.waitingGates > 0) return 0;
  if (group.workingWorkers > 0 || group.runtimeState === "working") return 1;
  if (group.totalWorkers > 0) return 2;
  return 3;
}

/**
 * Group active Bot Sessions with their recursively nested Worker Seats
 * (respecting `coordinatorSessionKey`, `parentDispatchId`, and `treeDepth` up to depth 4).
 */
export function buildFleetSessionTree(snapshot: FleetPulseSnapshot): FleetSessionTreeGroup[] {
  const sessions = Array.isArray(snapshot.activeSessions) ? snapshot.activeSessions : [];
  const workers = sortWorkers(Array.isArray(snapshot.activeWorkers) ? snapshot.activeWorkers : []);

  const sessionByBotKey = new Map<string, FleetPulseSessionItem>();
  const sessionByTaskId = new Map<string, FleetPulseSessionItem>();
  const sessionByChatId = new Map<string, FleetPulseSessionItem>();

  for (const s of sessions) {
    sessionByBotKey.set(`${s.botId}::${s.sessionKey}`, s);
    if (s.legacyTaskId) {
      sessionByTaskId.set(s.legacyTaskId, s);
    }
    if (s.chatSessionId) {
      sessionByChatId.set(s.chatSessionId, s);
    }
  }

  const workerById = new Map<string, FleetPulseWorkerItem>();
  for (const w of workers) {
    workerById.set(w.dispatchId, w);
  }

  const findRootWorker = (worker: FleetPulseWorkerItem): FleetPulseWorkerItem => {
    let cur = worker;
    const seen = new Set<string>([cur.dispatchId]);
    while (cur.parentDispatchId) {
      const parent = workerById.get(cur.parentDispatchId);
      if (!parent || seen.has(parent.dispatchId)) break;
      seen.add(parent.dispatchId);
      cur = parent;
    }
    return cur;
  };

  const matchSessionForWorker = (worker: FleetPulseWorkerItem): FleetPulseSessionItem | null => {
    const root = findRootWorker(worker);
    for (const candidate of [worker, root]) {
      if (candidate.coordinatorSessionKey) {
        const direct = sessionByBotKey.get(
          `${candidate.managerId}::${candidate.coordinatorSessionKey}`,
        );
        if (direct) return direct;
      }
      if (candidate.taskId) {
        const byTask =
          sessionByTaskId.get(candidate.taskId) ??
          sessionByBotKey.get(`${candidate.managerId}::task:web:${candidate.taskId}`);
        if (byTask) return byTask;
      }
      if (candidate.chatSessionId) {
        const byChat = sessionByChatId.get(candidate.chatSessionId);
        if (byChat) return byChat;
      }
    }
    return null;
  };

  const groupWorkers = new Map<string, FleetPulseWorkerItem[]>();
  const groupSession = new Map<string, FleetPulseSessionItem | null>();
  const orphanMeta = new Map<
    string,
    { botId: string; botName: string; title: string; routeHash: string; projectId: string | null }
  >();

  for (const s of sessions) {
    const key = `${s.botId}::${s.sessionKey}`;
    groupSession.set(key, s);
    groupWorkers.set(key, []);
  }

  for (const w of workers) {
    const matched = matchSessionForWorker(w);
    if (matched) {
      const key = `${matched.botId}::${matched.sessionKey}`;
      const bucket = groupWorkers.get(key);
      if (bucket) {
        bucket.push(w);
      } else {
        groupSession.set(key, matched);
        groupWorkers.set(key, [w]);
      }
    } else {
      const root = findRootWorker(w);
      const scope = root.coordinatorSessionKey || root.taskId || root.chatSessionId || "direct";
      const key = `orphan::${root.managerId}::${scope}`;
      if (!groupWorkers.has(key)) {
        groupSession.set(key, null);
        groupWorkers.set(key, []);
        orphanMeta.set(key, {
          botId: root.managerId,
          botName: root.botName,
          title: root.taskId || root.coordinatorSessionKey || root.title || root.seatKey,
          routeHash: buildWorkerRouteHash(root),
          projectId: root.projectId,
        });
      }
      groupWorkers.get(key)!.push(w);
    }
  }

  const buildSubtree = (
    bucket: FleetPulseWorkerItem[],
    session: FleetPulseSessionItem | null,
  ): FleetWorkerTreeNode[] => {
    const localIds = new Set(bucket.map((w) => w.dispatchId));
    const childrenByParent = new Map<string, FleetPulseWorkerItem[]>();
    const roots: FleetPulseWorkerItem[] = [];

    for (const w of sortWorkers(bucket)) {
      const pid = w.parentDispatchId;
      if (pid && pid !== w.dispatchId && localIds.has(pid)) {
        const list = childrenByParent.get(pid);
        if (list) list.push(w);
        else childrenByParent.set(pid, [w]);
      } else {
        roots.push(w);
      }
    }

    const visited = new Set<string>();
    const makeNode = (w: FleetPulseWorkerItem, depth: number): FleetWorkerTreeNode => {
      visited.add(w.dispatchId);
      const clampedDepth = Math.min(4, Math.max(1, depth));
      const rawChildren = childrenByParent.get(w.dispatchId) ?? [];
      const childNodes: FleetWorkerTreeNode[] = [];
      for (const child of rawChildren) {
        if (visited.has(child.dispatchId)) continue;
        childNodes.push(makeNode(child, clampedDepth + 1));
      }
      return {
        worker: w,
        depth: clampedDepth,
        children: childNodes,
        resolvedWorkDir: resolveWorkerWorkDir(w, session),
      };
    };

    const result: FleetWorkerTreeNode[] = [];
    for (const root of roots) {
      if (visited.has(root.dispatchId)) continue;
      result.push(makeNode(root, Math.max(1, root.treeDepth)));
    }
    // Cycle-safety fallback: attach any remaining cyclic members at root depth.
    for (const w of sortWorkers(bucket)) {
      if (!visited.has(w.dispatchId)) {
        result.push(makeNode(w, Math.max(1, w.treeDepth)));
      }
    }
    return result;
  };

  const groups: FleetSessionTreeGroup[] = [];
  for (const [groupKey, bucket] of groupWorkers.entries()) {
    const sess = groupSession.get(groupKey) ?? null;
    const workerNodes = buildSubtree(bucket, sess);
    const workingWorkers = bucket.filter(
      (w) => w.state === "working" || w.state === "starting",
    ).length;

    if (sess) {
      groups.push({
        session: sess,
        groupKey,
        botId: sess.botId,
        botName: sess.botName,
        title: sess.title,
        projectId: sess.projectId,
        projectName: sess.projectName,
        runtimeState:
          sess.runtimeState === "needs_you"
            ? "needs_you"
            : workingWorkers > 0 || sess.runtimeState === "working"
              ? "working"
              : "idle",
        waitingGates: sess.waitingGates,
        routeHash: buildSessionRouteHash(sess),
        resolvedWorkDir: resolveSessionWorkDir(sess, bucket),
        lastActiveAt: sess.lastActiveAt,
        workers: workerNodes,
        totalWorkers: Math.max(bucket.length, sess.activeWorkerCount),
        workingWorkers,
      });
    } else {
      const meta = orphanMeta.get(groupKey)!;
      groups.push({
        session: null,
        groupKey,
        botId: meta.botId,
        botName: meta.botName,
        title: meta.title,
        projectId: meta.projectId,
        projectName: null,
        runtimeState: workingWorkers > 0 ? "working" : "idle",
        waitingGates: 0,
        routeHash: meta.routeHash,
        resolvedWorkDir: resolveSessionWorkDir(null, bucket),
        lastActiveAt: bucket[0]?.updatedAt ?? null,
        workers: workerNodes,
        totalWorkers: bucket.length,
        workingWorkers,
      });
    }
  }

  groups.sort((a, b) => {
    const pa = sessionGroupPriority(a);
    const pb = sessionGroupPriority(b);
    if (pa !== pb) return pa - pb;
    return (b.lastActiveAt || "").localeCompare(a.lastActiveAt || "");
  });

  return groups;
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
        taskStatus: asNonEmptyString(s.task_status),
        primaryWorkDir: asNonEmptyString(s.primary_work_dir),
        worktreePath: asNonEmptyString(s.worktree_path),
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
        parentDispatchId: asNonEmptyString(w.parent_dispatch_id),
        treeDepth: toTreeDepth(w.tree_depth),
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
    if (
      ev.type === "gate.changed" ||
      ev.type === "task.changed" ||
      ev.type === "resync_required" ||
      ev.type === "work_item.updated" ||
      ev.type === "work_item.needs_you" ||
      ev.type === "contract_gate.blocked"
    ) {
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
            coordinatorSessionKey:
              rawWorker && "coordinator_session_key" in rawWorker
                ? asNonEmptyString(rawWorker.coordinator_session_key)
                : w.coordinatorSessionKey,
            workDir:
              rawWorker && "work_dir" in rawWorker
                ? (asNonEmptyString(rawWorker.work_dir) ?? w.workDir)
                : w.workDir,
            parentDispatchId:
              rawWorker && "parent_dispatch_id" in rawWorker
                ? asNonEmptyString(rawWorker.parent_dispatch_id)
                : w.parentDispatchId,
            treeDepth:
              rawWorker && "tree_depth" in rawWorker
                ? toTreeDepth(rawWorker.tree_depth)
                : w.treeDepth,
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
            parentDispatchId: asNonEmptyString(rawWorker.parent_dispatch_id),
            treeDepth: toTreeDepth(rawWorker.tree_depth),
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
    const toolName = asNonEmptyString(meta?.tool_name) ?? asNonEmptyString(meta?.name);
    const argsSummary = asNonEmptyString(meta?.args_summary);
    const elapsedMs =
      typeof meta?.elapsed_ms === "number" && Number.isFinite(meta.elapsed_ms) && meta.elapsed_ms >= 0
        ? Math.floor(meta.elapsed_ms)
        : null;
    const structuredToolSummary =
      actKind === "tool" && toolName
        ? rawKind === "tool_end" && elapsedMs !== null
          ? `${toolName}${argsSummary ? ` · ${argsSummary}` : ""} (${elapsedMs}ms)`
          : argsSummary
            ? `${toolName} · ${argsSummary}`
            : toolName
        : null;
    const summary =
      actKind === "idle"
        ? null
        : condenseActivitySummary(meta?.label ?? structuredToolSummary ?? data.text ?? toolName) ??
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
        parentDispatchId: null,
        treeDepth: 1,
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
