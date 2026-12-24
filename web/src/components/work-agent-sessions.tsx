import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import {
  Archive,
  Bot,
  Check,
  ChevronDown,
  ChevronRight,
  Cpu,
  FolderInput,
  Loader2,
  MessageSquare,
  Pencil,
  Plus,
  RotateCcw,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import { ImportSessionDialog } from "@/components/import-session-dialog";
import { LiveWorkerStateIndicator, liveWorkerStateLabel } from "@/components/live-worker-panel";
import { isPlainClick } from "@/components/work-row";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import {
  fetchChatSessions,
  fetchChatTargets,
  fetchManagers,
  type ChatSession,
} from "@/lib/api";
import { listLiveWorkers, type LiveWorkerSummary } from "@/lib/api-live-workers";
import { OPEN_IMPORT_SESSION_EVENT } from "@/lib/api-session-import";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { newManagerSessionId } from "@/lib/use-work-manager-conversation";
import { callV1, V1Error } from "@/lib/v1";
import { FIND_UNAVAILABLE, formatWhen, workStatusLabel, type WorkSelection } from "@/lib/work";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const HEADER_ICON_BTN = `flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 ${FOCUS}`;
const ROW_ACTION_BTN = `flex h-6 w-6 shrink-0 pointer-coarse:h-9 pointer-coarse:w-9 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 ${FOCUS}`;

export const DEFAULT_DIGITAL_EMPLOYEE_NAME = "秘书";
export const DEFAULT_SECRETARY_NAME = DEFAULT_DIGITAL_EMPLOYEE_NAME;
export const DEFAULT_BOT_NAME = DEFAULT_DIGITAL_EMPLOYEE_NAME;

/** Resolves the built-in default Secretary Bot display name: respects custom names, normalizes generic defaults. */
export function digitalEmployeeDisplayName(rawName?: string | null): string {
  const trimmed = rawName?.trim();
  const normalized = trimmed?.toLowerCase();
  if (
    !trimmed
    || trimmed === "管家"
    || trimmed === "数字员工"
    || trimmed === "前台秘书"
    || trimmed === "秘书"
    || normalized === "manager"
    || normalized === "manager (管家)"
    || normalized === "manager(管家)"
    || normalized === "digital employee"
    || normalized === "front-desk secretary"
    || normalized === "secretary"
  ) {
    return DEFAULT_DIGITAL_EMPLOYEE_NAME;
  }
  return trimmed;
}

export interface ManagerRosterItem {
  id: string;
  name: string;
  enabled: boolean;
  busy?: boolean;
}

export interface UnifiedManagerSession {
  sessionId: string;
  originManagerId: string;
  originManagerLabel?: string;
  title: string;
  channel: string;
  messageCount: number;
  lastActivityAt: string | null;
  preview: string;
  state: "active" | "archived";
  isNamedOperator: boolean;
  resident: boolean;
}

export interface UnifiedTaskSession {
  key: string;
  taskId: string;
  managerId: string;
  title: string;
  taskStatus: string | null;
  coordinatorMode: string | null;
  activeWorkerCount: number;
  totalWorkerCount: number;
  resident: boolean;
  lastActivityAt: string | null;
}

interface ManagerSessionsListResponse {
  sessions?: {
    key: string;
    kind: string;
    name: string;
    resident?: boolean;
    last_active_at?: string | null;
    session_id?: string;
    state?: "active" | "archived";
    created_at?: string;
    task_id?: string;
    task_status?: string | null;
    coordinator_mode?: string | null;
    active_worker_count?: number;
    total_worker_count?: number;
  }[];
}

export function channelBadgeLabel(channel: string, locale: "zh" | "en" = "zh"): string {
  const en = locale === "en";
  switch (channel) {
    case "web":
      return en ? "Web" : "网页";
    case "lark":
      return en ? "Lark" : "飞书";
    case "lark_bot":
      return en ? "Lark" : "飞书";
    case "telegram":
      return en ? "Telegram" : "电报";
    case "api":
      return en ? "API" : "接口";
    default:
      return channel ? (en ? "External" : "外部") : (en ? "Web" : "网页");
  }
}

export async function fetchManagerRoster(signal?: AbortSignal): Promise<ManagerRosterItem[]> {
  const byId = new Map<string, ManagerRosterItem>();
  byId.set("manager", { id: "manager", name: DEFAULT_DIGITAL_EMPLOYEE_NAME, enabled: true });

  const [managersRes, targetsRes] = await Promise.allSettled([
    fetchManagers(),
    fetchChatTargets(signal),
  ]);

  if (managersRes.status === "fulfilled" && Array.isArray(managersRes.value)) {
    for (const m of managersRes.value) {
      if (!m?.id) continue;
      if ((m.enabled === false || m.archived) && m.id !== "manager") continue;
      const busy = m.state?.busy === true;
      byId.set(m.id, {
        id: m.id,
        name: m.id === "manager" ? digitalEmployeeDisplayName(m.name) : (m.name?.trim() || m.id),
        enabled: m.enabled !== false,
        busy,
      });
    }
  }

  if (targetsRes.status === "fulfilled" && Array.isArray(targetsRes.value)) {
    for (const target of targetsRes.value) {
      if (target.kind !== "manager" || !target.id) continue;
      if (!byId.has(target.id)) {
        byId.set(target.id, {
          id: target.id,
          name: target.id === "manager" ? digitalEmployeeDisplayName(target.name) : (target.name?.trim() || target.id),
          enabled: true,
        });
      }
    }
  }

  const list = [...byId.values()];
  list.sort((a, b) => (a.id === "manager" ? -1 : b.id === "manager" ? 1 : a.name.localeCompare(b.name, "zh-CN")));
  return list;
}

function summarizeSessionTitle(session: ChatSession, namedTitle?: string | null): string {
  if (namedTitle?.trim()) return namedTitle.trim();
  if (session.title?.trim()) return session.title.trim();
  if (session.client?.name?.trim()) return session.client.name.trim();
  const firstLine = (session.last_content || "").replace(/\s+/g, " ").trim();
  if (firstLine) return firstLine.length > 26 ? `${firstLine.slice(0, 26)}…` : firstLine;
  return `会话 ${session.session_id.slice(-6)}`;
}

function extractTaskSessionId(row: NonNullable<ManagerSessionsListResponse["sessions"]>[number]): string {
  if (typeof row.task_id === "string" && row.task_id.trim()) return row.task_id.trim();
  const keyMatch = /^task:[^:]+:(.+)$/.exec(row.key || "");
  if (keyMatch?.[1]) return keyMatch[1].trim();
  if (typeof row.session_id === "string" && row.session_id.trim()) return row.session_id.trim();
  return "";
}

export async function fetchManagerSessionBundle(
  managerId = "manager",
  signal?: AbortSignal,
): Promise<{ sessions: UnifiedManagerSession[]; taskSessions: UnifiedTaskSession[] }> {
  const [chatRes, runtimeRes, managersRes, targetsRes] = await Promise.allSettled([
    fetchChatSessions(managerId, signal),
    callV1<ManagerSessionsListResponse>(
      "/api/v1/manager_sessions/list",
      managerId === "manager" ? {} : { manager_id: managerId },
      { signal },
    ),
    managerId === "manager" ? fetchManagers() : Promise.resolve([]),
    managerId === "manager" ? fetchChatTargets(signal) : Promise.resolve([]),
  ]);

  const chatSessions = chatRes.status === "fulfilled" && Array.isArray(chatRes.value) ? chatRes.value : [];
  const runtimeSessions =
    runtimeRes.status === "fulfilled" && runtimeRes.value && !("status" in runtimeRes.value) && Array.isArray(runtimeRes.value.sessions)
      ? runtimeRes.value.sessions
      : [];

  const operatorMeta = new Map<string, { name: string; state: "active" | "archived"; resident: boolean; lastActiveAt: string | null }>();
  const taskSessionsById = new Map<string, UnifiedTaskSession>();
  for (const row of runtimeSessions) {
    if (row.kind === "operator" && row.session_id) {
      operatorMeta.set(row.session_id, {
        name: row.name,
        state: row.state === "archived" ? "archived" : "active",
        resident: row.resident === true,
        lastActiveAt: row.last_active_at ?? row.created_at ?? null,
      });
    } else if (row.kind === "task") {
      const taskId = extractTaskSessionId(row);
      if (!taskId) continue;
      taskSessionsById.set(taskId, {
        key: row.key,
        taskId,
        managerId,
        title: row.name?.trim() || taskId,
        taskStatus: row.task_status ?? null,
        coordinatorMode: row.coordinator_mode ?? null,
        activeWorkerCount: typeof row.active_worker_count === "number" ? row.active_worker_count : 0,
        totalWorkerCount: typeof row.total_worker_count === "number" ? row.total_worker_count : 0,
        resident: row.resident === true,
        lastActivityAt: row.last_active_at ?? row.created_at ?? null,
      });
    }
  }

  const merged = new Map<string, UnifiedManagerSession>();
  for (const s of chatSessions) {
    if (!s?.session_id) continue;
    const meta = operatorMeta.get(s.session_id);
    merged.set(s.session_id, {
      sessionId: s.session_id,
      originManagerId: managerId,
      title: summarizeSessionTitle(s, meta?.name || s.title),
      channel: s.client ? "api" : (s.channel || "web"),
      messageCount: typeof s.message_count === "number" ? s.message_count : 0,
      lastActivityAt: s.last_message_at || meta?.lastActiveAt || s.first_message_at || null,
      preview: (s.last_content || "").replace(/\s+/g, " ").trim(),
      state: meta?.state ?? (s.state === "archived" ? "archived" : "active"),
      isNamedOperator: Boolean(meta),
      resident: meta?.resident ?? false,
    });
  }

  for (const [sessionId, meta] of operatorMeta.entries()) {
    if (merged.has(sessionId)) continue;
    merged.set(sessionId, {
      sessionId,
      originManagerId: managerId,
      title: meta.name,
      channel: "web",
      messageCount: 0,
      lastActivityAt: meta.lastActiveAt,
      preview: "",
      state: meta.state,
      isNamedOperator: true,
      resident: meta.resident,
    });
  }

  // Aggregate non-empty historical sessions from scenario / retired manager-* targets so
  // users keep uninterrupted access to legacy threads after consolidating into "manager".
  if (managerId === "manager") {
    const scenarioLabels = new Map<string, string>();
    if (managersRes.status === "fulfilled" && Array.isArray(managersRes.value)) {
      for (const m of managersRes.value) {
        if (!m?.id || m.id === "manager" || !m.id.startsWith("manager-")) continue;
        scenarioLabels.set(m.id, m.name?.trim() || m.id);
      }
    }
    if (targetsRes.status === "fulfilled" && Array.isArray(targetsRes.value)) {
      for (const target of targetsRes.value) {
        if (target.kind !== "manager" || !target.id || target.id === "manager" || !target.id.startsWith("manager-")) continue;
        if (!scenarioLabels.has(target.id)) {
          scenarioLabels.set(target.id, target.name?.trim() || target.id);
        }
      }
    }

    const scenarios = [...scenarioLabels.entries()];
    if (scenarios.length > 0) {
      const legacyResults = await Promise.allSettled(
        scenarios.map(([id]) => fetchChatSessions(id, signal)),
      );
      for (let i = 0; i < scenarios.length; i += 1) {
        const res = legacyResults[i];
        if (res.status !== "fulfilled" || !Array.isArray(res.value)) continue;
        const [originId, originLabel] = scenarios[i];
        for (const s of res.value) {
          if (!s?.session_id) continue;
          const count = typeof s.message_count === "number" ? s.message_count : 0;
          if (count <= 0) continue;
          if (merged.has(s.session_id)) continue;
          merged.set(s.session_id, {
            sessionId: s.session_id,
            originManagerId: originId,
            originManagerLabel: originLabel,
            title: summarizeSessionTitle(s, s.title),
            channel: s.client ? "api" : (s.channel || "web"),
            messageCount: count,
            lastActivityAt: s.last_message_at || s.first_message_at || null,
            preview: (s.last_content || "").replace(/\s+/g, " ").trim(),
            state: s.state === "archived" ? "archived" : "active",
            isNamedOperator: false,
            resident: false,
          });
        }
      }
    }
  }

  const sessions = [...merged.values()].sort((a, b) => {
    const ta = a.lastActivityAt ? Date.parse(a.lastActivityAt) || 0 : 0;
    const tb = b.lastActivityAt ? Date.parse(b.lastActivityAt) || 0 : 0;
    return tb - ta;
  });

  const taskSessions = [...taskSessionsById.values()].sort((a, b) => {
    const ta = a.lastActivityAt ? Date.parse(a.lastActivityAt) || 0 : 0;
    const tb = b.lastActivityAt ? Date.parse(b.lastActivityAt) || 0 : 0;
    return tb - ta;
  });

  return { sessions, taskSessions };
}

export async function fetchUnifiedManagerSessions(
  managerId = "manager",
  signal?: AbortSignal,
): Promise<UnifiedManagerSession[]> {
  const bundle = await fetchManagerSessionBundle(managerId, signal);
  return bundle.sessions;
}

function defaultSessionName(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `会话 ${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
}

function managerSessionPayload<T extends Record<string, unknown>>(managerId: string, body: T): T & { manager_id?: string } {
  return managerId === "manager" ? body : { manager_id: managerId, ...body };
}

export async function createNewAgentSession(managerId = "manager"): Promise<string> {
  try {
    const res = await callV1<{ session_id?: string }>(
      "/api/v1/manager_sessions/create",
      managerSessionPayload(managerId, { name: defaultSessionName() }),
    );
    if (res && !("status" in res) && typeof res.session_id === "string" && res.session_id) {
      return res.session_id;
    }
  } catch {
    // Fall back to a lightweight web thread id if operator_sessions is unavailable or at cap.
  }
  return newManagerSessionId();
}

export async function restoreOperatorSession(sessionId: string, managerId = "manager"): Promise<boolean> {
  try {
    const res = await callV1<{ state?: string }>(
      "/api/v1/manager_sessions/restore",
      managerSessionPayload(managerId, { session_id: sessionId }),
    );
    return Boolean(res && !("status" in res) && res.state === "active");
  } catch {
    return false;
  }
}

function usesNamedOperatorApi(item: UnifiedManagerSession): boolean {
  return item.isNamedOperator;
}

function formatSessionRenameError(err: unknown): string {
  if (err instanceof V1Error) {
    switch (err.details?.reason) {
      case "name_empty":
        return "会话名称不能为空";
      case "name_too_long":
        return "会话名称不能超过 40 个字符";
      case "name_invalid_character":
        return "会话名称包含不支持的字符";
      case "name_reserved":
        return "不能使用保留名称（main / 主会话）";
      case "name_taken":
        return "已有同名活跃会话，请更换名称";
      default:
        return err.message || "重命名失败，请稍后重试";
    }
  }
  return err instanceof Error && err.message ? err.message : "重命名失败，请稍后重试";
}

export async function renameUnifiedSession(
  item: UnifiedManagerSession,
  name: string,
): Promise<{ ok: boolean; title?: string; error?: string }> {
  const trimmed = name.trim();
  if (!trimmed) {
    return { ok: false, error: "会话名称不能为空" };
  }
  if (trimmed.length > 40) {
    return { ok: false, error: "会话名称不能超过 40 个字符" };
  }
  try {
    if (usesNamedOperatorApi(item)) {
      const res = await callV1<{ name?: string }>(
        "/api/v1/manager_sessions/rename",
        managerSessionPayload(item.originManagerId, {
          session_id: item.sessionId,
          name: trimmed,
        }),
      );
      if (res && !("status" in res)) {
        return { ok: true, title: res.name?.trim() || trimmed };
      }
      return { ok: false, error: "重命名失败，请稍后重试" };
    }
    const res = await callV1<{ title?: string | null }>("/api/v1/operator_chat/update_session", {
      session_id: item.sessionId,
      title: trimmed,
    });
    if (res && !("status" in res)) {
      return { ok: true, title: res.title?.trim() || trimmed };
    }
    return { ok: false, error: "重命名失败，请稍后重试" };
  } catch (err) {
    return { ok: false, error: formatSessionRenameError(err) };
  }
}

export async function archiveUnifiedSession(item: UnifiedManagerSession): Promise<boolean> {
  try {
    if (usesNamedOperatorApi(item)) {
      const res = await callV1<{ state?: string }>(
        "/api/v1/manager_sessions/archive",
        managerSessionPayload(item.originManagerId, {
          session_id: item.sessionId,
        }),
      );
      return Boolean(res && !("status" in res) && res.state === "archived");
    }
    const res = await callV1<{ state?: string }>("/api/v1/operator_chat/update_session", {
      session_id: item.sessionId,
      state: "archived",
    });
    return Boolean(res && !("status" in res) && res.state === "archived");
  } catch {
    return false;
  }
}

export async function restoreUnifiedSession(item: UnifiedManagerSession): Promise<boolean> {
  try {
    if (usesNamedOperatorApi(item)) {
      const res = await callV1<{ state?: string }>(
        "/api/v1/manager_sessions/restore",
        managerSessionPayload(item.originManagerId, {
          session_id: item.sessionId,
        }),
      );
      return Boolean(res && !("status" in res) && res.state === "active");
    }
    const res = await callV1<{ state?: string }>("/api/v1/operator_chat/update_session", {
      session_id: item.sessionId,
      state: "active",
    });
    return Boolean(res && !("status" in res) && res.state === "active");
  } catch {
    return false;
  }
}

function sessionRowKey(item: Pick<UnifiedManagerSession, "originManagerId" | "sessionId">): string {
  return `${item.originManagerId}:${item.sessionId}`;
}

interface TaskWorkersEntry {
  loading: boolean;
  loaded: boolean;
  workers: LiveWorkerSummary[];
  error: string | null;
}

function isTaskSessionRunning(status: string | null): boolean {
  return (
    status === "running"
    || status === "executing"
    || status === "planning"
    || status === "assigned"
    || status === "verifying"
  );
}

function taskSessionStatusDotClass(status: string | null): string {
  switch (status) {
    case "running":
    case "executing":
    case "planning":
    case "assigned":
    case "verifying":
      return "bg-primary";
    case "waiting_user":
    case "awaiting_budget":
    case "waiting":
    case "pending":
      return "bg-warning";
    case "completed":
      return "bg-success";
    case "failed":
      return "bg-destructive";
    default:
      return "bg-muted-foreground/70";
  }
}

export function WorkAgentSessions({
  selection,
  activeManagerSessionId,
  preferredProjectId = null,
  refreshToken = 0,
  finderAvailable,
  newSessionButtonRef,
  selectedLiveWorkerDispatchId = null,
  selectedTaskManagerId = null,
  onFind,
  onOpenManager,
  onOpenTask,
  onSelectSession,
  onSelectLiveWorker,
  onBeforeNavigate,
}: {
  selection: WorkSelection;
  activeManagerSessionId?: string;
  preferredProjectId?: string | null;
  refreshToken?: number;
  finderAvailable?: boolean;
  newSessionButtonRef?: RefObject<HTMLButtonElement | null>;
  selectedLiveWorkerDispatchId?: string | null;
  selectedTaskManagerId?: string | null;
  onFind?: () => void;
  onOpenManager: (managerId?: string) => void;
  onOpenTask?: (taskId: string) => void;
  onSelectSession?: (managerId: string, sessionId: string) => void;
  onSelectLiveWorker?: (taskId: string, worker: LiveWorkerSummary) => void;
  onBeforeNavigate?: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const selectedSessionId = selection.kind === "manager" ? (selection.sessionId || activeManagerSessionId || "") : "";
  const selectedManagerId = selection.kind === "manager" ? (selection.managerId || "manager") : "";
  const selectedTaskId = selection.kind === "task" ? selection.taskId : "";
  const [roster, setRoster] = useState<ManagerRosterItem[]>([]);
  const [employeeName, setEmployeeName] = useState<string>(DEFAULT_DIGITAL_EMPLOYEE_NAME);
  const [employeeBusy, setEmployeeBusy] = useState<boolean>(false);
  const [sessions, setSessions] = useState<UnifiedManagerSession[]>([]);
  const [taskSessions, setTaskSessions] = useState<UnifiedTaskSession[]>([]);
  const [backOfficeSessions, setBackOfficeSessions] = useState<UnifiedManagerSession[]>([]);
  const [backOfficeTaskSessions, setBackOfficeTaskSessions] = useState<UnifiedTaskSession[]>([]);
  const [stickyBackOfficeId, setStickyBackOfficeId] = useState<string | null>(null);
  const [expandedTaskIds, setExpandedTaskIds] = useState<Record<string, boolean>>({});
  const [taskWorkers, setTaskWorkers] = useState<Record<string, TaskWorkersEntry>>({});
  const [creating, setCreating] = useState<boolean>(false);
  const [importOpen, setImportOpen] = useState<boolean>(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [archivedOpen, setArchivedOpen] = useState<boolean>(false);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState<string>("");
  const [renameError, setRenameError] = useState<string | null>(null);
  const [savingRename, setSavingRename] = useState<boolean>(false);
  const renameInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    const onOpenImport = () => setImportOpen(true);
    window.addEventListener(OPEN_IMPORT_SESSION_EVENT, onOpenImport);
    return () => window.removeEventListener(OPEN_IMPORT_SESSION_EVENT, onOpenImport);
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    fetchManagerRoster(ctrl.signal).then((items) => {
      if (!live) return;
      setRoster(items);
      const primary = items.find((m) => m.id === "manager");
      if (primary) {
        setEmployeeName(digitalEmployeeDisplayName(primary.name));
        setEmployeeBusy(primary.busy === true);
      }
    }).catch(() => {});
    return () => { live = false; ctrl.abort(); };
  }, [refreshToken]);

  const backOfficeEmployees = roster.filter((m) => m.id !== "manager" && m.enabled);
  const isBackOfficeManager = (id: string | null | undefined): id is string =>
    Boolean(id && backOfficeEmployees.some((m) => m.id === id));

  useEffect(() => {
    if (selection.kind === "manager") {
      setStickyBackOfficeId(isBackOfficeManager(selectedManagerId) ? selectedManagerId : null);
    } else if (selection.kind === "task" && isBackOfficeManager(selectedTaskManagerId)) {
      setStickyBackOfficeId(selectedTaskManagerId);
    }
  }, [selection.kind, selectedManagerId, selectedTaskManagerId, roster]);

  const taskOwnerEmployeeId =
    selection.kind === "task" && isBackOfficeManager(selectedTaskManagerId)
      ? selectedTaskManagerId
      : selection.kind === "task"
        && isBackOfficeManager(stickyBackOfficeId)
        && backOfficeTaskSessions.some((ts) => ts.taskId === selectedTaskId)
        ? stickyBackOfficeId
        : null;

  const activeEmployeeId =
    selection.kind === "manager" && isBackOfficeManager(selectedManagerId)
      ? selectedManagerId
      : taskOwnerEmployeeId ?? "manager";

  const loadSessions = useCallback((signal?: AbortSignal) => {
    fetchManagerSessionBundle("manager", signal).then((bundle) => {
      if (signal?.aborted) return;
      setSessions(bundle.sessions);
      setTaskSessions(bundle.taskSessions);
    }).catch(() => {});
  }, []);

  const loadBackOfficeSessions = useCallback((managerId: string, signal?: AbortSignal) => {
    if (!managerId || managerId === "manager") {
      setBackOfficeSessions([]);
      setBackOfficeTaskSessions([]);
      return;
    }
    fetchManagerSessionBundle(managerId, signal).then((bundle) => {
      if (signal?.aborted) return;
      setBackOfficeSessions(bundle.sessions);
      setBackOfficeTaskSessions(bundle.taskSessions);
    }).catch(() => {});
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    loadSessions(ctrl.signal);
    return () => ctrl.abort();
  }, [refreshToken, loadSessions]);

  useEffect(() => {
    if (activeEmployeeId === "manager") {
      setBackOfficeSessions([]);
      setBackOfficeTaskSessions([]);
      return;
    }
    const ctrl = new AbortController();
    loadBackOfficeSessions(activeEmployeeId, ctrl.signal);
    return () => ctrl.abort();
  }, [activeEmployeeId, refreshToken, loadBackOfficeSessions]);

  useEffect(() => {
    if (!editingKey) return;
    const input = renameInputRef.current;
    if (input) {
      input.focus();
      input.select();
    }
  }, [editingKey]);

  const activeSessions = sessions.filter((s) => s.state !== "archived");
  const archivedSessions = sessions.filter((s) => s.state === "archived");
  const activeBackOfficeSessions = backOfficeSessions.filter((s) => s.state !== "archived");
  const displayEmployeeName =
    locale === "en" && employeeName === DEFAULT_DIGITAL_EMPLOYEE_NAME
      ? "Secretary"
      : employeeName;

  const refreshActiveBundles = useCallback(() => {
    loadSessions();
    if (activeEmployeeId !== "manager") {
      loadBackOfficeSessions(activeEmployeeId);
    }
  }, [loadSessions, loadBackOfficeSessions, activeEmployeeId]);

  const handleNewSession = async (targetManagerId = activeEmployeeId) => {
    if (creating) return;
    setCreating(true);
    try {
      const nextId = await createNewAgentSession(targetManagerId);
      onBeforeNavigate?.();
      if (onSelectSession) onSelectSession(targetManagerId, nextId);
      else onOpenManager(targetManagerId);
      refreshActiveBundles();
    } finally {
      setCreating(false);
    }
  };

  const loadWorkersForTask = useCallback(async (taskId: string) => {
    setTaskWorkers((prev) => ({
      ...prev,
      [taskId]: {
        loading: true,
        loaded: prev[taskId]?.loaded ?? false,
        workers: prev[taskId]?.workers ?? [],
        error: null,
      },
    }));
    try {
      const res = await listLiveWorkers(taskId);
      setTaskWorkers((prev) => ({
        ...prev,
        [taskId]: {
          loading: false,
          loaded: true,
          workers: res.workers,
          error: null,
        },
      }));
    } catch (err) {
      setTaskWorkers((prev) => ({
        ...prev,
        [taskId]: {
          loading: false,
          loaded: false,
          workers: prev[taskId]?.workers ?? [],
          error: errorText(err),
        },
      }));
    }
  }, []);

  const toggleTaskSessionExpand = (taskId: string) => {
    const nextExpanded = !expandedTaskIds[taskId];
    setExpandedTaskIds((prev) => ({ ...prev, [taskId]: nextExpanded }));
    if (nextExpanded) {
      const entry = taskWorkers[taskId];
      if (!entry?.loaded && !entry?.loading) {
        void loadWorkersForTask(taskId);
      }
    }
  };

  const navigateToTask = (taskId: string) => {
    onBeforeNavigate?.();
    if (onOpenTask) {
      onOpenTask(taskId);
    } else {
      window.location.hash = `work/task/${encodeURIComponent(taskId)}`;
    }
  };

  const beginRename = (item: UnifiedManagerSession) => {
    setEditingKey(sessionRowKey(item));
    setDraftTitle(item.title);
    setRenameError(null);
  };

  const cancelRename = () => {
    setEditingKey(null);
    setDraftTitle("");
    setRenameError(null);
  };

  const commitRename = async (item: UnifiedManagerSession) => {
    if (savingRename) return;
    setSavingRename(true);
    setRenameError(null);
    try {
      const res = await renameUnifiedSession(item, draftTitle);
      if (!res.ok) {
        setRenameError(res.error || "重命名失败，请稍后重试");
        return;
      }
      const nextTitle = res.title || draftTitle.trim();
      const applyTitle = (prev: UnifiedManagerSession[]) =>
        prev.map((row) =>
          sessionRowKey(row) === sessionRowKey(item) ? { ...row, title: nextTitle } : row,
        );
      setSessions(applyTitle);
      setBackOfficeSessions(applyTitle);
      setEditingKey(null);
      setDraftTitle("");
      setRenameError(null);
      refreshActiveBundles();
    } finally {
      setSavingRename(false);
    }
  };

  const handleArchive = async (item: UnifiedManagerSession) => {
    const rowKey = sessionRowKey(item);
    if (busyKey === rowKey) return;
    if (editingKey === rowKey) cancelRename();
    setBusyKey(rowKey);
    try {
      const ok = await archiveUnifiedSession(item);
      if (!ok) return;
      const sourceActive = item.originManagerId === activeEmployeeId && activeEmployeeId !== "manager"
        ? activeBackOfficeSessions
        : activeSessions;
      const remainingActive = sourceActive.filter((s) => sessionRowKey(s) !== rowKey);
      const applyArchived = (prev: UnifiedManagerSession[]) =>
        prev.map((row) => (sessionRowKey(row) === rowKey ? { ...row, state: "archived" as const } : row));
      setSessions(applyArchived);
      setBackOfficeSessions(applyArchived);
      refreshActiveBundles();
      const isCurrent =
        selection.kind === "manager"
        && selectedSessionId === item.sessionId
        && selectedManagerId === item.originManagerId;
      if (isCurrent) {
        onBeforeNavigate?.();
        if (remainingActive.length > 0 && onSelectSession) {
          onSelectSession(remainingActive[0].originManagerId, remainingActive[0].sessionId);
        } else {
          onOpenManager(item.originManagerId === "manager" ? "manager" : item.originManagerId);
        }
      }
    } finally {
      setBusyKey(null);
    }
  };

  const handleRestore = async (item: UnifiedManagerSession) => {
    const rowKey = sessionRowKey(item);
    if (busyKey === rowKey) return;
    if (editingKey === rowKey) cancelRename();
    setBusyKey(rowKey);
    try {
      const ok = await restoreUnifiedSession(item);
      if (!ok) return;
      const applyActive = (prev: UnifiedManagerSession[]) =>
        prev.map((row) => (sessionRowKey(row) === rowKey ? { ...row, state: "active" as const } : row));
      setSessions(applyActive);
      setBackOfficeSessions(applyActive);
      refreshActiveBundles();
      onBeforeNavigate?.();
      if (onSelectSession) onSelectSession(item.originManagerId, item.sessionId);
      else onOpenManager(item.originManagerId);
    } finally {
      setBusyKey(null);
    }
  };

  const renderTaskSessionsGroup = (ownerManagerId: string, items: UnifiedTaskSession[]) => {
    if (items.length === 0) return null;
    return (
      <div
        data-task-sessions-group={ownerManagerId}
        className="mt-1.5 border-t border-border/40 pt-1.5"
      >
        <div className="flex items-center justify-between px-2 pb-1 text-[10px] font-medium tracking-wide text-muted-foreground">
          <span>{tx("任务会话", "Task Sessions")}</span>
          <span className="tabular-nums">{items.length}</span>
        </div>
        <div className="space-y-0.5">
          {items.map((ts) => {
            const expanded = Boolean(expandedTaskIds[ts.taskId]);
            const entry = taskWorkers[ts.taskId];
            const isCurrentTask = selectedTaskId === ts.taskId;
            const statusText = ts.taskStatus ? workStatusLabel(ts.taskStatus, locale) : "";
            return (
              <div key={ts.key} data-task-session-id={ts.taskId}>
                <div className="flex items-center gap-0.5">
                  <button
                    type="button"
                    data-task-session-expand={ts.taskId}
                    aria-expanded={expanded}
                    aria-label={
                      expanded
                        ? tx(`收起任务 ${ts.title} 的活 Worker`, `Collapse live workers for ${ts.title}`)
                        : tx(`展开任务 ${ts.title} 的活 Worker`, `Expand live workers for ${ts.title}`)
                    }
                    title={expanded ? tx("收起活 Worker", "Collapse live workers") : tx("展开活 Worker", "Expand live workers")}
                    onClick={() => toggleTaskSessionExpand(ts.taskId)}
                    className={cn(
                      "flex h-6 w-5 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground pointer-coarse:h-11 pointer-coarse:w-8",
                      FOCUS,
                    )}
                  >
                    {expanded ? (
                      <ChevronDown className="h-3 w-3" aria-hidden="true" />
                    ) : (
                      <ChevronRight className="h-3 w-3" aria-hidden="true" />
                    )}
                  </button>
                  <button
                    type="button"
                    data-task-session-select={ts.taskId}
                    aria-current={isCurrentTask && !selectedLiveWorkerDispatchId ? "page" : undefined}
                    onClick={() => {
                      if (ownerManagerId !== "manager") setStickyBackOfficeId(ownerManagerId);
                      navigateToTask(ts.taskId);
                    }}
                    className={cn(
                      "flex min-w-0 flex-1 items-center gap-1.5 rounded-lg px-1.5 py-1 text-left text-xs transition-colors pointer-coarse:min-h-11",
                      FOCUS,
                      isCurrentTask
                        ? "bg-muted/80 font-medium text-foreground"
                        : "text-foreground/85 hover:bg-accent/75",
                    )}
                  >
                    {isTaskSessionRunning(ts.taskStatus) ? (
                      <Loader2
                        aria-hidden="true"
                        data-task-running-spinner=""
                        className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary"
                      />
                    ) : (
                      <span
                        aria-hidden="true"
                        title={statusText || undefined}
                        className={cn("h-1.5 w-1.5 shrink-0 rounded-full", taskSessionStatusDotClass(ts.taskStatus))}
                      />
                    )}
                    <span className="min-w-0 flex-1 truncate" title={ts.title}>
                      {ts.title}
                    </span>
                    {(ts.activeWorkerCount > 0 || ts.totalWorkerCount > 0) && (
                      <span
                        data-task-session-worker-count={ts.taskId}
                        title={tx(
                          `${ts.activeWorkerCount} 个活跃席位 / 共 ${ts.totalWorkerCount} 个`,
                          `${ts.activeWorkerCount} active / ${ts.totalWorkerCount} total workers`,
                        )}
                        className={cn(
                          "shrink-0 rounded px-1 py-0 text-[10px] font-medium tabular-nums",
                          ts.activeWorkerCount > 0
                            ? "bg-primary/15 text-primary"
                            : "bg-muted/80 text-muted-foreground",
                        )}
                      >
                        {ts.activeWorkerCount > 0
                          ? tx(`${ts.activeWorkerCount} 活`, `${ts.activeWorkerCount} live`)
                          : `${ts.totalWorkerCount}W`}
                      </span>
                    )}
                  </button>
                </div>

                {expanded && (
                  <div
                    data-task-session-workers={ts.taskId}
                    className="ml-2.5 mt-0.5 space-y-0.5 border-l border-border/55 pl-3"
                  >
                    {entry?.loading ? (
                      <div className="flex items-center gap-1.5 px-1.5 py-1 text-[11px] text-muted-foreground">
                        <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                        <span>{tx("加载活 Worker…", "Loading live workers…")}</span>
                      </div>
                    ) : entry?.error ? (
                      <div
                        role="alert"
                        className="flex items-center justify-between gap-1 rounded px-1.5 py-1 text-[11px] text-destructive"
                      >
                        <span className="min-w-0 truncate">{entry.error}</span>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            onClick={() => void loadWorkersForTask(ts.taskId)}
                            className={cn("underline-offset-2 hover:underline", FOCUS)}
                          >
                            {tx("重试", "Retry")}
                          </button>
                          <button
                            type="button"
                            aria-label={tx("关闭错误", "Dismiss error")}
                            onClick={() =>
                              setTaskWorkers((prev) => ({
                                ...prev,
                                [ts.taskId]: { ...prev[ts.taskId], error: null },
                              }))
                            }
                            className={cn("rounded p-0.5 hover:bg-accent", FOCUS)}
                          >
                            <X className="h-2.5 w-2.5" aria-hidden="true" />
                          </button>
                        </div>
                      </div>
                    ) : !entry?.loaded ? (
                      <div className="flex items-center justify-between gap-1.5 px-1.5 py-1 text-[11px] text-muted-foreground">
                        <span>{tx("尚未加载席位", "Seats not loaded")}</span>
                        <button
                          type="button"
                          data-task-session-reload={ts.taskId}
                          onClick={() => void loadWorkersForTask(ts.taskId)}
                          className={cn(
                            "rounded px-1 py-0.5 text-[11px] font-medium text-primary underline-offset-2 hover:underline",
                            FOCUS,
                          )}
                        >
                          {tx("重新加载", "Reload")}
                        </button>
                      </div>
                    ) : entry.workers.length === 0 ? (
                      <p className="px-1.5 py-1 text-[11px] text-muted-foreground">
                        {tx("暂无活 Worker 席位", "No live workers")}
                      </p>
                    ) : (
                      entry.workers.map((worker) => {
                        const isSelectedWorker = selectedLiveWorkerDispatchId === worker.dispatch_id;
                        const roleHint =
                          worker.role_kind === "review" && worker.review_mode === "async"
                            ? tx("跟审", "Shadow")
                            : liveWorkerStateLabel(worker.state, locale);
                        return (
                          <button
                            key={worker.dispatch_id}
                            type="button"
                            data-live-worker-seat={worker.seat_key}
                            data-live-worker-dispatch={worker.dispatch_id}
                            aria-current={isSelectedWorker ? "true" : undefined}
                            onClick={() => {
                              if (ownerManagerId !== "manager") setStickyBackOfficeId(ownerManagerId);
                              onBeforeNavigate?.();
                              if (onSelectLiveWorker) onSelectLiveWorker(ts.taskId, worker);
                              else navigateToTask(ts.taskId);
                            }}
                            className={cn(
                              "flex w-full min-w-0 items-center gap-1.5 rounded-md px-1.5 py-1 text-left text-[11px] transition-colors pointer-coarse:min-h-11",
                              FOCUS,
                              isSelectedWorker
                                ? "bg-primary/12 font-medium text-primary"
                                : "text-foreground/85 hover:bg-accent/70",
                            )}
                          >
                            <LiveWorkerStateIndicator state={worker.state} />
                            <Cpu className="h-3 w-3 shrink-0 opacity-65" aria-hidden="true" />
                            <span className="min-w-0 flex-1 truncate font-mono">{worker.seat_key}</span>
                            <span className="shrink-0 rounded bg-muted/75 px-1 py-0 text-[10px] text-muted-foreground">
                              {roleHint}
                            </span>
                          </button>
                        );
                      })
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>
    );
  };

  const isPrimarySelected =
    selection.kind === "manager"
    && selectedManagerId === "manager"
    && !sessions.some((s) => s.sessionId === selectedSessionId && s.originManagerId === selectedManagerId);

  const renderSessionRow = (item: UnifiedManagerSession, archived: boolean) => {
    const rowKey = sessionRowKey(item);
    const isCurrent =
      selection.kind === "manager"
      && selectedSessionId === item.sessionId
      && selectedManagerId === item.originManagerId;
    const isLegacyScenario = item.originManagerId !== "manager";
    const isEditing = editingKey === rowKey;
    const isBusy = busyKey === rowKey;

    if (isEditing) {
      return (
        <div key={rowKey} data-editing-session-id={item.sessionId} className="space-y-0.5 rounded-lg bg-muted/60 px-1.5 py-1">
          <form
            className="flex items-center gap-1"
            onSubmit={(event) => {
              event.preventDefault();
              void commitRename(item);
            }}
          >
            <input
              ref={renameInputRef}
              type="text"
              value={draftTitle}
              disabled={savingRename}
              aria-label={`编辑会话名称 ${item.title}`}
              onChange={(event) => {
                setDraftTitle(event.target.value);
                if (renameError) setRenameError(null);
              }}
              onKeyDown={(event) => {
                if (event.key === "Escape") {
                  event.preventDefault();
                  cancelRename();
                }
              }}
              className={cn(
                "min-w-0 flex-1 rounded border border-border bg-background px-1.5 py-0.5 text-xs text-foreground",
                FOCUS,
              )}
            />
            <button
              type="submit"
              aria-label="保存会话名称"
              title="保存 (Enter)"
              disabled={savingRename}
              className={ROW_ACTION_BTN}
            >
              <Check className="h-3 w-3 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
            </button>
            <button
              type="button"
              aria-label="取消重命名"
              title="取消 (Esc)"
              disabled={savingRename}
              onClick={cancelRename}
              className={ROW_ACTION_BTN}
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          </form>
          {renameError && (
            <p role="alert" className="px-1 text-[11px] text-destructive">
              {renameError}
            </p>
          )}
        </div>
      );
    }

    return (
      <div key={rowKey} className="group flex items-center gap-0.5">
        <button
          type="button"
          data-session-id={item.sessionId}
          data-origin-manager-id={item.originManagerId}
          aria-current={isCurrent ? "true" : undefined}
          onClick={() => {
            onBeforeNavigate?.();
            if (onSelectSession) onSelectSession(item.originManagerId, item.sessionId);
            else onOpenManager(item.originManagerId);
          }}
          className={cn(
            "flex min-w-0 flex-1 flex-col gap-0.5 rounded-lg px-2 py-1.5 text-left transition-colors",
            FOCUS,
            isCurrent
              ? "bg-muted/80 text-foreground"
              : archived
                ? "text-muted-foreground hover:bg-accent/60 hover:text-foreground"
                : "text-foreground/85 hover:bg-accent/75",
          )}
        >
          <div className="flex min-w-0 items-center gap-1.5">
            <MessageSquare className="h-3 w-3 shrink-0 opacity-60" aria-hidden="true" />
            <span
              className="min-w-0 flex-1 truncate text-xs font-medium"
              onDoubleClick={(event) => {
                event.stopPropagation();
                beginRename(item);
              }}
            >
              {item.title}
            </span>
            {isLegacyScenario && item.originManagerLabel && (
              <span
                data-legacy-scenario-badge=""
                title={`历史场景会话 · ${item.originManagerLabel}`}
                className="max-w-20 shrink-0 truncate rounded bg-muted/60 px-1 py-0 text-[10px] text-muted-foreground"
              >
                {item.originManagerLabel}
              </span>
            )}
            <span className="shrink-0 rounded bg-muted/75 px-1 py-0 text-[10px] text-muted-foreground">
              {channelBadgeLabel(item.channel, locale)}
            </span>
          </div>
          <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
            <span className="min-w-0 flex-1 truncate">
              {item.preview || (item.messageCount > 0 ? tx(`${item.messageCount} 条消息`, `${item.messageCount} messages`) : tx("空会话", "Empty session"))}
            </span>
            {item.lastActivityAt && (
              <span className="shrink-0 tabular-nums text-[10px]">{formatWhen(item.lastActivityAt)}</span>
            )}
          </div>
        </button>
        <div className="flex shrink-0 items-center opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100 pointer-coarse:opacity-100">
          <button
            type="button"
            aria-label={tx(`重命名会话 ${item.title}`, `Rename session ${item.title}`)}
            title={tx("重命名会话", "Rename session")}
            disabled={isBusy}
            onClick={() => beginRename(item)}
            className={ROW_ACTION_BTN}
          >
            <Pencil className="h-3 w-3" aria-hidden="true" />
          </button>
          {archived ? (
            <button
              type="button"
              aria-label={tx(`恢复会话 ${item.title}`, `Restore session ${item.title}`)}
              title={tx("恢复会话", "Restore session")}
              disabled={isBusy}
              onClick={() => void handleRestore(item)}
              className={ROW_ACTION_BTN}
            >
              <RotateCcw className="h-3 w-3" aria-hidden="true" />
            </button>
          ) : (
            <button
              type="button"
              aria-label={tx(`归档会话 ${item.title}`, `Archive session ${item.title}`)}
              title={tx("归档会话", "Archive session")}
              disabled={isBusy}
              onClick={() => void handleArchive(item)}
              className={ROW_ACTION_BTN}
            >
              <Archive className="h-3 w-3" aria-hidden="true" />
            </button>
          )}
        </div>
      </div>
    );
  };

  return (
    <div data-work-agents="">
      <WorkCollapsibleSection
        id="sessions"
        title={tx("会话", "Sessions")}
        count={activeSessions.length > 0 ? activeSessions.length : undefined}
        summary={displayEmployeeName}
        defaultOpen={true}
        bodyClassName="px-2 pb-2"
        actions={
          <>
            {onFind && (
              <button
                type="button"
                aria-label={tx("查找会话或任务", "Search sessions or tasks")}
                title={finderAvailable === false ? FIND_UNAVAILABLE : tx("查找会话或任务 (⌘K)", "Search sessions or tasks (⌘K)")}
                disabled={finderAvailable === false}
                aria-describedby={finderAvailable === false ? "work-find-reason" : undefined}
                onClick={() => { if (finderAvailable !== false) onFind(); }}
                className={HEADER_ICON_BTN}
              >
                <Search className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            )}
            <button
              type="button"
              aria-label={tx("导入本机 CLI 会话", "Import local CLI session")}
              title={tx("导入本机 CLI 会话 (Claude / Codex / Agy)", "Import local CLI session (Claude / Codex / Agy)")}
              onClick={() => setImportOpen(true)}
              className={HEADER_ICON_BTN}
            >
              <FolderInput className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            <button
              ref={newSessionButtonRef}
              type="button"
              aria-label={tx("新建会话", "New session")}
              title={tx("新建会话 (N)", "New session (N)")}
              disabled={creating}
              onClick={() => void handleNewSession()}
              className={HEADER_ICON_BTN}
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </>
        }
      >
        {finderAvailable === false && (
          <p id="work-find-reason" className="px-2 pb-1 text-[11px] text-muted-foreground">
            {FIND_UNAVAILABLE}
          </p>
        )}

        {activeSessions.length === 0 ? (
          <a
            href="#work/manager"
            aria-current={selection.kind === "manager" && isPrimarySelected ? "page" : undefined}
            onClick={(event) => {
              if (!isPlainClick(event)) return;
              event.preventDefault();
              onBeforeNavigate?.();
              onOpenManager("manager");
            }}
            className={cn(
              "flex min-w-0 items-center gap-2 rounded-lg px-2 py-1.5 text-sm transition-colors pointer-coarse:min-h-11",
              FOCUS,
              selection.kind === "manager" && isPrimarySelected
                ? "bg-muted/80 font-medium text-foreground"
                : "text-foreground/85 hover:bg-accent/75",
            )}
          >
            <Sparkles className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate">{displayEmployeeName}</span>
            {employeeBusy && (
              <span
                className="inline-flex shrink-0 items-center"
                title={tx("处理中", "Busy")}
                aria-label={tx("处理中", "Busy")}
              >
                <Loader2
                  aria-hidden="true"
                  className="h-3 w-3 motion-safe:animate-spin text-primary"
                />
              </span>
            )}
          </a>
        ) : (
          <div
            data-agent-sessions="manager"
            aria-label={tx("会话记录", "Session history")}
            className="max-h-56 space-y-0.5 overflow-y-auto overscroll-contain pr-0.5"
          >
            {isPrimarySelected && (
              <a
                href="#work/manager"
                aria-current="page"
                onClick={(event) => {
                  if (!isPlainClick(event)) return;
                  event.preventDefault();
                  onBeforeNavigate?.();
                  onOpenManager("manager");
                }}
                className={cn(
                  "flex min-w-0 items-center gap-2 rounded-lg bg-muted/80 px-2 py-1.5 text-xs font-medium text-foreground transition-colors",
                  FOCUS,
                )}
              >
                <Sparkles className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate">{displayEmployeeName}</span>
                <span className="shrink-0 text-[10px] text-muted-foreground">{tx("新对话", "New chat")}</span>
              </a>
            )}
            {activeSessions.slice(0, 30).map((item) => renderSessionRow(item, false))}
          </div>
        )}

        {renderTaskSessionsGroup("manager", taskSessions)}

        {archivedSessions.length > 0 && (
          <div className="mt-1.5 border-t border-border/40 pt-1">
            <button
              type="button"
              data-archived-sessions-toggle=""
              aria-expanded={archivedOpen}
              onClick={() => setArchivedOpen((prev) => !prev)}
              className={cn(
                "flex w-full items-center gap-1.5 rounded-md px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground",
                FOCUS,
              )}
            >
              {archivedOpen ? (
                <ChevronDown className="h-3 w-3 shrink-0" aria-hidden="true" />
              ) : (
                <ChevronRight className="h-3 w-3 shrink-0" aria-hidden="true" />
              )}
              <Archive className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
              <span>{tx(`已归档 (${archivedSessions.length})`, `Archived (${archivedSessions.length})`)}</span>
            </button>
            {archivedOpen && (
              <div
                data-archived-sessions-list=""
                aria-label={tx("已归档会话", "Archived sessions")}
                className="mt-0.5 max-h-40 space-y-0.5 overflow-y-auto overscroll-contain pr-0.5"
              >
                {archivedSessions.map((item) => renderSessionRow(item, true))}
              </div>
            )}
          </div>
        )}
      </WorkCollapsibleSection>
      {backOfficeEmployees.length > 0 && (
        <div data-work-backoffice-employees="">
          <WorkCollapsibleSection
            id="backoffice-employees"
            title={tx("Bots", "Bots")}
            count={backOfficeEmployees.length}
            defaultOpen={true}
            bodyClassName="px-2 pb-2"
          >
            <div className="space-y-0.5">
              {backOfficeEmployees.map((emp) => {
                const isSelected = selection.kind === "manager" && selectedManagerId === emp.id;
                const isExpandedEmployee = activeEmployeeId === emp.id;
                return (
                  <div key={emp.id}>
                    <div className="group flex items-center gap-0.5">
                      <button
                        type="button"
                        data-backoffice-employee-id={emp.id}
                        aria-current={isSelected ? "page" : undefined}
                        onClick={() => {
                          onBeforeNavigate?.();
                          onOpenManager(emp.id);
                        }}
                        className={cn(
                          "flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs transition-colors pointer-coarse:min-h-11",
                          FOCUS,
                          isSelected
                            ? "bg-muted/80 font-medium text-foreground"
                            : "text-foreground/85 hover:bg-accent/75",
                        )}
                      >
                        <Bot className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                        <span className="min-w-0 flex-1 truncate">{emp.name}</span>
                        {emp.busy && (
                          <span
                            className="inline-flex shrink-0 items-center"
                            title={tx("处理中", "Busy")}
                            aria-label={tx("处理中", "Busy")}
                          >
                            <Loader2
                              aria-hidden="true"
                              className="h-3 w-3 motion-safe:animate-spin text-primary"
                            />
                          </span>
                        )}
                      </button>
                      {isExpandedEmployee && (
                        <button
                          type="button"
                          data-backoffice-new-session={emp.id}
                          aria-label={tx(`为 ${emp.name} 新建会话`, `New session for ${emp.name}`)}
                          title={tx(`为 ${emp.name} 新建会话`, `New session for ${emp.name}`)}
                          disabled={creating}
                          onClick={() => void handleNewSession(emp.id)}
                          className={ROW_ACTION_BTN}
                        >
                          <Plus className="h-3 w-3" aria-hidden="true" />
                        </button>
                      )}
                    </div>
                    {isExpandedEmployee && (activeBackOfficeSessions.length > 0 || backOfficeTaskSessions.length > 0) && (
                      <div
                        data-agent-sessions={emp.id}
                        className="ml-2.5 mt-1 space-y-1 border-l border-border/55 pl-2"
                      >
                        {activeBackOfficeSessions.length > 0 && (
                          <div className="space-y-0.5">
                            {activeBackOfficeSessions.slice(0, 15).map((item) => renderSessionRow(item, false))}
                          </div>
                        )}
                        {renderTaskSessionsGroup(emp.id, backOfficeTaskSessions)}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </WorkCollapsibleSection>
        </div>
      )}
      <ImportSessionDialog
        open={importOpen}
        preferredProjectId={preferredProjectId}
        onClose={() => setImportOpen(false)}
        onImported={(managerId, sessionId) => {
          loadSessions();
          onBeforeNavigate?.();
          if (onSelectSession) onSelectSession(managerId, sessionId);
          else onOpenManager(managerId);
        }}
      />
    </div>
  );
}
