import { useCallback, useEffect, useState, type RefObject } from "react";
import { MessageSquare, Plus, RotateCcw, Search, Sparkles } from "lucide-react";
import { isPlainClick } from "@/components/work-row";
import { WorkCollapsibleSection } from "@/components/work-collapsible-section";
import {
  fetchChatSessions,
  fetchChatTargets,
  fetchManagers,
  type ChatSession,
} from "@/lib/api";
import { newManagerSessionId } from "@/lib/use-work-manager-conversation";
import { callV1 } from "@/lib/v1";
import { FIND_UNAVAILABLE, formatWhen, type WorkSelection } from "@/lib/work";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const HEADER_ICON_BTN = `flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 ${FOCUS}`;

export const DEFAULT_DIGITAL_EMPLOYEE_NAME = "数字员工";

/** Resolves the primary Digital Employee display name: respects custom names, retires default "管家". */
export function digitalEmployeeDisplayName(rawName?: string | null): string {
  const trimmed = rawName?.trim();
  const normalized = trimmed?.toLowerCase();
  if (
    !trimmed
    || trimmed === "管家"
    || normalized === "manager"
    || normalized === "manager (管家)"
    || normalized === "manager(管家)"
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
  }[];
}

export function channelBadgeLabel(channel: string): string {
  switch (channel) {
    case "web":
      return "网页";
    case "lark":
      return "飞书";
    case "lark_bot":
      return "飞书";
    case "telegram":
      return "电报";
    case "api":
      return "接口";
    default:
      return channel ? "外部" : "网页";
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
      if (m.enabled === false && m.id !== "manager") continue;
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

function summarizeSessionTitle(session: ChatSession, namedTitle?: string): string {
  if (namedTitle?.trim()) return namedTitle.trim();
  if (session.client?.name?.trim()) return session.client.name.trim();
  const firstLine = (session.last_content || "").replace(/\s+/g, " ").trim();
  if (firstLine) return firstLine.length > 26 ? `${firstLine.slice(0, 26)}…` : firstLine;
  return `会话 ${session.session_id.slice(-6)}`;
}

export async function fetchUnifiedManagerSessions(
  managerId = "manager",
  signal?: AbortSignal,
): Promise<UnifiedManagerSession[]> {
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
  for (const row of runtimeSessions) {
    if (row.kind === "operator" && row.session_id) {
      operatorMeta.set(row.session_id, {
        name: row.name,
        state: row.state === "archived" ? "archived" : "active",
        resident: row.resident === true,
        lastActiveAt: row.last_active_at ?? row.created_at ?? null,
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
      title: summarizeSessionTitle(s, meta?.name),
      channel: s.client ? "api" : (s.channel || "web"),
      messageCount: typeof s.message_count === "number" ? s.message_count : 0,
      lastActivityAt: s.last_message_at || meta?.lastActiveAt || s.first_message_at || null,
      preview: (s.last_content || "").replace(/\s+/g, " ").trim(),
      state: meta?.state ?? "active",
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
            title: summarizeSessionTitle(s),
            channel: s.client ? "api" : (s.channel || "web"),
            messageCount: count,
            lastActivityAt: s.last_message_at || s.first_message_at || null,
            preview: (s.last_content || "").replace(/\s+/g, " ").trim(),
            state: "active",
            isNamedOperator: false,
            resident: false,
          });
        }
      }
    }
  }

  return [...merged.values()].sort((a, b) => {
    const ta = a.lastActivityAt ? Date.parse(a.lastActivityAt) || 0 : 0;
    const tb = b.lastActivityAt ? Date.parse(b.lastActivityAt) || 0 : 0;
    return tb - ta;
  });
}

function defaultSessionName(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `会话 ${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
}

export async function createNewAgentSession(managerId = "manager"): Promise<string> {
  if (managerId === "manager") {
    try {
      const res = await callV1<{ session_id?: string }>("/api/v1/manager_sessions/create", {
        name: defaultSessionName(),
      });
      if (res && !("status" in res) && typeof res.session_id === "string" && res.session_id) {
        return res.session_id;
      }
    } catch {
      // Fall back to a lightweight web thread id if operator_sessions is unavailable or at cap.
    }
  }
  return newManagerSessionId();
}

export async function restoreOperatorSession(sessionId: string): Promise<boolean> {
  try {
    const res = await callV1<{ state?: string }>("/api/v1/manager_sessions/restore", { session_id: sessionId });
    return Boolean(res && !("status" in res) && res.state === "active");
  } catch {
    return false;
  }
}

export function WorkAgentSessions({
  selection,
  activeManagerSessionId,
  refreshToken = 0,
  finderAvailable,
  newSessionButtonRef,
  onFind,
  onOpenManager,
  onSelectSession,
  onBeforeNavigate,
}: {
  selection: WorkSelection;
  activeManagerSessionId?: string;
  refreshToken?: number;
  finderAvailable?: boolean;
  newSessionButtonRef?: RefObject<HTMLButtonElement | null>;
  onFind?: () => void;
  onOpenManager: (managerId?: string) => void;
  onSelectSession?: (managerId: string, sessionId: string) => void;
  onBeforeNavigate?: () => void;
}) {
  const selectedSessionId = selection.kind === "manager" ? (selection.sessionId || activeManagerSessionId || "") : "";
  const selectedManagerId = selection.kind === "manager" ? (selection.managerId || "manager") : "";
  const [employeeName, setEmployeeName] = useState<string>(DEFAULT_DIGITAL_EMPLOYEE_NAME);
  const [employeeBusy, setEmployeeBusy] = useState<boolean>(false);
  const [sessions, setSessions] = useState<UnifiedManagerSession[]>([]);
  const [creating, setCreating] = useState<boolean>(false);
  const [restoringId, setRestoringId] = useState<string | null>(null);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    fetchManagerRoster(ctrl.signal).then((items) => {
      if (!live) return;
      const primary = items.find((m) => m.id === "manager");
      if (primary) {
        setEmployeeName(digitalEmployeeDisplayName(primary.name));
        setEmployeeBusy(primary.busy === true);
      }
    }).catch(() => {});
    return () => { live = false; ctrl.abort(); };
  }, [refreshToken]);

  const loadSessions = useCallback((signal?: AbortSignal) => {
    fetchUnifiedManagerSessions("manager", signal).then((rows) => {
      if (signal?.aborted) return;
      setSessions(rows);
    }).catch(() => {});
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    loadSessions(ctrl.signal);
    return () => ctrl.abort();
  }, [refreshToken, loadSessions]);

  const handleNewSession = async () => {
    if (creating) return;
    setCreating(true);
    try {
      const nextId = await createNewAgentSession("manager");
      onBeforeNavigate?.();
      if (onSelectSession) onSelectSession("manager", nextId);
      else onOpenManager("manager");
      loadSessions();
    } finally {
      setCreating(false);
    }
  };

  const handleRestore = async (sessionId: string) => {
    setRestoringId(sessionId);
    try {
      const ok = await restoreOperatorSession(sessionId);
      if (ok) {
        loadSessions();
        onBeforeNavigate?.();
        onSelectSession?.("manager", sessionId);
      }
    } finally {
      setRestoringId(null);
    }
  };

  const isPrimarySelected =
    selection.kind === "manager"
    && !sessions.some((s) => s.sessionId === selectedSessionId && s.originManagerId === selectedManagerId);

  return (
    <div data-work-agents="">
      <WorkCollapsibleSection
        id="sessions"
        title="会话"
        count={sessions.length > 0 ? sessions.length : undefined}
        defaultOpen={true}
        bodyClassName="px-2 pb-2"
        actions={
          <>
            {onFind && (
              <button
                type="button"
                aria-label="查找会话或任务"
                title={finderAvailable === false ? FIND_UNAVAILABLE : "查找会话或任务 (⌘K)"}
                disabled={finderAvailable === false}
                aria-describedby={finderAvailable === false ? "work-find-reason" : undefined}
                onClick={() => { if (finderAvailable !== false) onFind(); }}
                className={HEADER_ICON_BTN}
              >
                <Search className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            )}
            <button
              ref={newSessionButtonRef}
              type="button"
              aria-label="新建会话"
              title="新建会话 (N)"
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

        {sessions.length === 0 ? (
          <a
            href="#work/manager"
            aria-current={selection.kind === "manager" ? "page" : undefined}
            onClick={(event) => {
              if (!isPlainClick(event)) return;
              event.preventDefault();
              onBeforeNavigate?.();
              onOpenManager("manager");
            }}
            className={cn(
              "flex min-w-0 items-center gap-2 rounded-lg px-2 py-1.5 text-sm transition-colors pointer-coarse:min-h-11",
              FOCUS,
              selection.kind === "manager"
                ? "bg-muted/80 font-medium text-foreground"
                : "text-foreground/85 hover:bg-accent/75",
            )}
          >
            <Sparkles className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate">{employeeName}</span>
            {employeeBusy && (
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" aria-label="处理中" />
            )}
          </a>
        ) : (
          <div
            data-agent-sessions="manager"
            aria-label="会话记录"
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
                <span className="min-w-0 flex-1 truncate">{employeeName}</span>
                <span className="shrink-0 text-[10px] text-muted-foreground">新对话</span>
              </a>
            )}
            {sessions.slice(0, 30).map((item) => {
              const isCurrent =
                selection.kind === "manager"
                && selectedSessionId === item.sessionId
                && selectedManagerId === item.originManagerId;
              const isLegacyScenario = item.originManagerId !== "manager";
              return (
                <div key={`${item.originManagerId}:${item.sessionId}`} className="group flex items-center gap-1">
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
                        : "text-foreground/85 hover:bg-accent/75",
                    )}
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <MessageSquare className="h-3 w-3 shrink-0 opacity-60" aria-hidden="true" />
                      <span className="min-w-0 flex-1 truncate text-xs font-medium">{item.title}</span>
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
                        {channelBadgeLabel(item.channel)}
                      </span>
                      {item.state === "archived" && (
                        <span className="shrink-0 rounded bg-muted px-1 text-[10px] text-muted-foreground">已归档</span>
                      )}
                    </div>
                    <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                      <span className="min-w-0 flex-1 truncate">
                        {item.preview || (item.messageCount > 0 ? `${item.messageCount} 条消息` : "空会话")}
                      </span>
                      {item.lastActivityAt && (
                        <span className="shrink-0 tabular-nums text-[10px]">{formatWhen(item.lastActivityAt)}</span>
                      )}
                    </div>
                  </button>
                  {item.state === "archived" && (
                    <button
                      type="button"
                      aria-label={`恢复会话 ${item.title}`}
                      title="恢复会话"
                      disabled={restoringId === item.sessionId}
                      onClick={() => void handleRestore(item.sessionId)}
                      className={cn(
                        "flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground",
                        FOCUS,
                      )}
                    >
                      <RotateCcw className="h-3 w-3" aria-hidden="true" />
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </WorkCollapsibleSection>
    </div>
  );
}
