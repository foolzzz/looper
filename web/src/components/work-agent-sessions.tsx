import { useCallback, useEffect, useState } from "react";
import { Bot, ChevronDown, ChevronRight, MessageSquare, Plus, RotateCcw } from "lucide-react";
import { isPlainClick } from "@/components/work-row";
import {
  fetchChatSessions,
  fetchChatTargets,
  fetchManagers,
  type ChatSession,
} from "@/lib/api";
import { newManagerSessionId } from "@/lib/use-work-manager-conversation";
import { callV1 } from "@/lib/v1";
import { formatWhen, type WorkSelection } from "@/lib/work";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

export interface ManagerRosterItem {
  id: string;
  name: string;
  enabled: boolean;
  busy?: boolean;
}

export interface UnifiedManagerSession {
  sessionId: string;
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
  byId.set("manager", { id: "manager", name: "管家", enabled: true });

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
        name: m.id === "manager" ? (m.name?.trim() || "管家") : (m.name?.trim() || m.id),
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
          name: target.id === "manager" ? (target.name?.trim() || "管家") : (target.name?.trim() || target.id),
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
  const [chatRes, runtimeRes] = await Promise.allSettled([
    fetchChatSessions(managerId, signal),
    callV1<ManagerSessionsListResponse>(
      "/api/v1/manager_sessions/list",
      managerId === "manager" ? {} : { manager_id: managerId },
      { signal },
    ),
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
  onOpenManager,
  onSelectSession,
  onBeforeNavigate,
}: {
  selection: WorkSelection;
  activeManagerSessionId?: string;
  refreshToken?: number;
  onOpenManager: (managerId?: string) => void;
  onSelectSession?: (managerId: string, sessionId: string) => void;
  onBeforeNavigate?: () => void;
}) {
  const selectedManagerId = selection.kind === "manager" ? (selection.managerId || "manager") : null;
  const selectedSessionId = selection.kind === "manager" ? (selection.sessionId || activeManagerSessionId || "") : "";
  const [managers, setManagers] = useState<ManagerRosterItem[]>([{ id: "manager", name: "管家", enabled: true }]);
  const [expandedManagerId, setExpandedManagerId] = useState<string>("manager");
  const [sessionsOpen, setSessionsOpen] = useState<boolean>(true);
  const [sessionsByManager, setSessionsByManager] = useState<Record<string, UnifiedManagerSession[]>>({});
  const [creatingFor, setCreatingFor] = useState<string | null>(null);
  const [restoringId, setRestoringId] = useState<string | null>(null);

  useEffect(() => {
    if (selectedManagerId) setExpandedManagerId(selectedManagerId);
  }, [selectedManagerId]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    fetchManagerRoster(ctrl.signal).then((items) => {
      if (live && items.length > 0) setManagers(items);
    }).catch(() => {});
    return () => { live = false; ctrl.abort(); };
  }, [refreshToken]);

  const loadSessions = useCallback((managerId: string, signal?: AbortSignal) => {
    fetchUnifiedManagerSessions(managerId, signal).then((rows) => {
      if (signal?.aborted) return;
      setSessionsByManager((prev) => ({ ...prev, [managerId]: rows }));
    }).catch(() => {});
  }, []);

  useEffect(() => {
    if (!sessionsOpen) return;
    const ctrl = new AbortController();
    loadSessions(expandedManagerId, ctrl.signal);
    return () => ctrl.abort();
  }, [expandedManagerId, sessionsOpen, refreshToken, loadSessions]);

  const handleNewSession = async (managerId: string) => {
    if (creatingFor) return;
    setCreatingFor(managerId);
    try {
      const nextId = await createNewAgentSession(managerId);
      onBeforeNavigate?.();
      if (onSelectSession) onSelectSession(managerId, nextId);
      else onOpenManager(managerId);
      setExpandedManagerId(managerId);
      setSessionsOpen(true);
      loadSessions(managerId);
    } finally {
      setCreatingFor(null);
    }
  };

  const handleRestore = async (managerId: string, sessionId: string) => {
    setRestoringId(sessionId);
    try {
      const ok = await restoreOperatorSession(sessionId);
      if (ok) {
        loadSessions(managerId);
        onBeforeNavigate?.();
        onSelectSession?.(managerId, sessionId);
      }
    } finally {
      setRestoringId(null);
    }
  };

  const sessions = sessionsByManager[expandedManagerId] ?? [];
  const hasMultipleManagers = managers.length > 1;
  const hasSessions = sessions.length > 0;

  return (
    <div data-work-agents="" className="space-y-1">
      <div className="flex items-center gap-1">
        <a
          href="#work/manager"
          aria-current={selection.kind === "manager" && (selection.managerId ?? "manager") === "manager" ? "page" : undefined}
          onClick={(event) => {
            if (!isPlainClick(event)) return;
            event.preventDefault();
            onBeforeNavigate?.();
            setExpandedManagerId("manager");
            onOpenManager("manager");
          }}
          className={cn(
            "flex min-w-0 flex-1 items-center rounded-md px-3 py-2 text-sm font-medium pointer-coarse:min-h-11",
            FOCUS,
            selection.kind === "manager" && (selection.managerId ?? "manager") === "manager"
              ? "bg-primary/10 text-primary"
              : "hover:bg-accent",
          )}
        >
          管家
        </a>
        <button
          type="button"
          aria-label="新建管家会话"
          title="新建会话"
          disabled={creatingFor === "manager"}
          onClick={() => void handleNewSession("manager")}
          className={cn(
            "flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            FOCUS,
          )}
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
        {hasSessions && (
          <button
            type="button"
            aria-label={sessionsOpen && expandedManagerId === "manager" ? "收起会话列表" : "展开会话列表"}
            aria-expanded={sessionsOpen && expandedManagerId === "manager"}
            onClick={() => {
              if (expandedManagerId !== "manager") {
                setExpandedManagerId("manager");
                setSessionsOpen(true);
              } else {
                setSessionsOpen((open) => !open);
              }
            }}
            className={cn(
              "flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
              FOCUS,
            )}
          >
            {sessionsOpen && expandedManagerId === "manager"
              ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
              : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
          </button>
        )}
      </div>

      {hasMultipleManagers && (
        <div role="list" aria-label="其他数字员工" className="space-y-0.5 pl-1">
          {managers.filter((item) => item.id !== "manager").map((agent) => {
            const isCurrent = selection.kind === "manager" && selection.managerId === agent.id;
            const isExpanded = sessionsOpen && expandedManagerId === agent.id;
            return (
              <div key={agent.id} role="listitem" className="flex items-center gap-1">
                <button
                  type="button"
                  aria-current={isCurrent ? "page" : undefined}
                  onClick={() => {
                    onBeforeNavigate?.();
                    setExpandedManagerId(agent.id);
                    setSessionsOpen(true);
                    onOpenManager(agent.id);
                  }}
                  className={cn(
                    "flex min-w-0 flex-1 items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-sm transition-colors",
                    FOCUS,
                    isCurrent ? "bg-primary/10 font-medium text-primary" : "text-foreground/90 hover:bg-accent",
                  )}
                >
                  <Bot className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <span className="min-w-0 flex-1 truncate">{agent.name}</span>
                  {agent.busy && (
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" aria-label="处理中" />
                  )}
                </button>
                <button
                  type="button"
                  aria-label={`新建 ${agent.name} 会话`}
                  title="新建会话"
                  disabled={creatingFor === agent.id}
                  onClick={() => void handleNewSession(agent.id)}
                  className={cn(
                    "flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                    FOCUS,
                  )}
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  aria-label={isExpanded ? `收起 ${agent.name} 会话` : `展开 ${agent.name} 会话`}
                  aria-expanded={isExpanded}
                  onClick={() => {
                    if (expandedManagerId !== agent.id) {
                      setExpandedManagerId(agent.id);
                      setSessionsOpen(true);
                    } else {
                      setSessionsOpen((open) => !open);
                    }
                  }}
                  className={cn(
                    "flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                    FOCUS,
                  )}
                >
                  {isExpanded
                    ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                    : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
                </button>
              </div>
            );
          })}
        </div>
      )}

      {sessionsOpen && hasSessions && (
        <div
          data-agent-sessions={expandedManagerId}
          aria-label="会话记录"
          className="ml-2 space-y-0.5 border-l border-border/70 pl-2 pt-0.5"
        >
          <div className="flex items-center justify-between px-1.5 py-0.5">
            <span className="text-[11px] font-medium text-muted-foreground">
              会话记录（{sessions.length}）
            </span>
            <button
              type="button"
              disabled={creatingFor === expandedManagerId}
              onClick={() => void handleNewSession(expandedManagerId)}
              className={cn(
                "rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                FOCUS,
              )}
            >
              {creatingFor === expandedManagerId ? "创建中…" : "新建会话"}
            </button>
          </div>
          <div className="max-h-48 space-y-0.5 overflow-y-auto overscroll-contain pr-0.5">
            {sessions.slice(0, 30).map((item) => {
              const isCurrent =
                selection.kind === "manager"
                && (selection.managerId ?? "manager") === expandedManagerId
                && selectedSessionId === item.sessionId;
              return (
                <div key={item.sessionId} className="group flex items-center gap-1">
                  <button
                    type="button"
                    data-session-id={item.sessionId}
                    aria-current={isCurrent ? "true" : undefined}
                    onClick={() => {
                      onBeforeNavigate?.();
                      if (onSelectSession) onSelectSession(expandedManagerId, item.sessionId);
                      else onOpenManager(expandedManagerId);
                    }}
                    className={cn(
                      "flex min-w-0 flex-1 flex-col gap-0.5 rounded-md px-2 py-1.5 text-left transition-colors",
                      FOCUS,
                      isCurrent
                        ? "bg-primary/10 text-primary"
                        : "text-foreground/85 hover:bg-accent/80",
                    )}
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <MessageSquare className="h-3 w-3 shrink-0 opacity-65" aria-hidden="true" />
                      <span className="min-w-0 flex-1 truncate text-xs font-medium">{item.title}</span>
                      <span className="shrink-0 rounded bg-muted/80 px-1 py-0 text-[10px] text-muted-foreground">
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
                  {item.state === "archived" && expandedManagerId === "manager" && (
                    <button
                      type="button"
                      aria-label={`恢复会话 ${item.title}`}
                      title="恢复会话"
                      disabled={restoringId === item.sessionId}
                      onClick={() => void handleRestore(expandedManagerId, item.sessionId)}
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
        </div>
      )}
    </div>
  );
}
