import { useCallback, useEffect, useState } from "react";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { relative } from "@/lib/leads-labels";
import { formatTokens, formatUsd } from "@/lib/usage";
import { V1Error, callV1 } from "@/lib/v1";

/** One row of `manager_sessions.list`. `context_tokens` stays null until context accounting lands. */
export interface ManagerSessionRow {
  key: string;
  kind: "main" | "group" | "dm" | "operator";
  name: string;
  resident: boolean;
  last_active_at: string | null;
  context_tokens: number | null;
  cost_usd: number | null;
  scope?: { id: string; version: number; audience: "operator" | "shared" } | null;
  retired?: boolean;
  session_id?: string;
  state?: "active" | "archived";
  archived_at?: string | null;
}

const AUDIENCE: Record<string, string> = { operator: "操作者", shared: "共享" };

function SessionMarks({ row }: { row: ManagerSessionRow }) {
  if (!row.scope && !row.retired) return null;
  return (
    <span className="inline-flex flex-wrap gap-1">
      {row.scope && <Badge variant="outline">{row.scope.id}</Badge>}
      {row.scope && <Badge variant="outline">{AUDIENCE[row.scope.audience] ?? row.scope.audience}</Badge>}
      {row.retired && <Badge variant="warning">已停用</Badge>}
    </span>
  );
}

interface SessionList {
  routing_enabled: boolean;
  group_turns_isolated?: boolean;
  group_isolation_reason?: string | null;
  sessions: ManagerSessionRow[];
}

const KIND: Record<ManagerSessionRow["kind"], string> = {
  main: "主会话", group: "群", dm: "他人私聊", operator: "操作者会话",
};
const RESET = "重置这个会话？管家会忘掉这里之前的对话，下一条消息开一个新会话。";
const CHAT_ARCHIVE_UNSUPPORTED = "当前服务端尚未开启群聊/私聊会话归档接口，仅支持归档操作者会话。";

function isList(value: SessionList | { status: string }): value is SessionList {
  return "sessions" in value;
}

function canArchiveRow(row: ManagerSessionRow): boolean {
  return (row.kind === "operator" && Boolean(row.session_id)) || row.kind === "group" || row.kind === "dm";
}

/** A Manager's sessions. Omit `managerId` for the default Manager (the dashboard). Routing off shows main and says so.
 *  Reset takes no manager id and always clears the default Manager, so a scenario list is read-only. */
export function ManagerSessions({ managerId }: { managerId?: string }) {
  const [view, setView] = useState<SessionList | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<ManagerSessionRow | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionKey, setActionKey] = useState<string | null>(null);
  const [showArchived, setShowArchived] = useState(false);
  const readOnly = managerId != null;

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const result = await callV1<SessionList>("/api/v1/manager_sessions/list",
        managerId ? { manager_id: managerId } : {}, { signal });
      if (signal?.aborted || !isList(result)) return;
      setView(result);
      setError("");
    } catch (caught) {
      if (signal?.aborted) return;
      setError(caught instanceof Error ? caught.message : String(caught));
    }
  }, [managerId]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const confirm = async () => {
    if (readOnly || !pending) return;
    setBusy(true);
    try {
      const result = await callV1<ManagerSessionRow>("/api/v1/manager_sessions/reset", { key: pending.key });
      if (!result || !("key" in result)) return;
      setPending(null);
      await load();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleArchive = async (row: ManagerSessionRow) => {
    if (readOnly || actionKey != null) return;
    setActionKey(row.key);
    setError("");
    setNotice("");
    try {
      if (row.kind === "operator" && row.session_id) {
        await callV1<ManagerSessionRow>("/api/v1/manager_sessions/archive", { session_id: row.session_id });
        await load();
      } else if (row.kind === "group" || row.kind === "dm") {
        await callV1("/api/v1/operator_chat/update_session", { session_id: row.key, state: "archived" });
        await load();
      }
    } catch (caught) {
      if (caught instanceof V1Error && (caught.status === 404 || caught.code === "not_found")) {
        setNotice(CHAT_ARCHIVE_UNSUPPORTED);
      } else {
        setError(caught instanceof Error ? caught.message : String(caught));
      }
    } finally {
      setActionKey(null);
    }
  };

  const handleRestore = async (row: ManagerSessionRow) => {
    if (readOnly || actionKey != null) return;
    setActionKey(row.key);
    setError("");
    setNotice("");
    try {
      if (row.kind === "operator" && row.session_id) {
        await callV1<ManagerSessionRow>("/api/v1/manager_sessions/restore", { session_id: row.session_id });
        await load();
      } else if (row.kind === "group" || row.kind === "dm") {
        await callV1("/api/v1/operator_chat/update_session", { session_id: row.key, state: "active" });
        await load();
      }
    } catch (caught) {
      if (caught instanceof V1Error && (caught.status === 404 || caught.code === "not_found")) {
        setNotice(CHAT_ARCHIVE_UNSUPPORTED);
      } else {
        setError(caught instanceof Error ? caught.message : String(caught));
      }
    } finally {
      setActionKey(null);
    }
  };

  const rows = view == null ? null : view.routing_enabled || view.group_turns_isolated ? view.sessions : view.sessions.filter((row) => row.kind === "main");
  const activeRows = rows == null ? null : rows.filter((row) => row.state !== "archived");
  const archivedRows = rows == null ? [] : rows.filter((row) => row.state === "archived");

  return (
    <div className="mt-4 space-y-2" aria-label="Manager sessions">
      <h3 className="text-xs font-medium text-muted-foreground">会话</h3>
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      {notice && <p role="status" className="text-xs text-muted-foreground">{notice}</p>}
      {view && !view.routing_enabled && !view.group_turns_isolated && (
        <p className="text-sm text-muted-foreground">按会话分开是关的，这里只显示主会话。</p>
      )}
      {view && !view.routing_enabled && view.group_turns_isolated && (
        <p className="text-sm text-muted-foreground">
          按会话分开是关的，但群聊回合与主会话隔离：{view.group_isolation_reason === "main_holds_profile"
            ? "主会话当前还保留着画像，在主会话发送 /new 开启新会话后才会恢复。" : "管家画像已开启。"}
        </p>
      )}
      {activeRows == null ? (
        <p className="text-sm text-muted-foreground">正在读取会话…</p>
      ) : activeRows.length === 0 && archivedRows.length === 0 ? (
        <p className="text-sm text-muted-foreground">没有会话。</p>
      ) : (
        <>
          {activeRows.length > 0 && (
            <>
              <ul className="space-y-3 sm:hidden">
                {activeRows.map((row) => (
                  <li key={row.key} className="space-y-1 border-t border-border pt-3 first:border-t-0 first:pt-0">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <p className="truncate font-medium">{row.name}</p>
                        <p className="text-xs text-muted-foreground">{KIND[row.kind]} · {row.resident ? "常驻" : "已回收"}</p>
                        <SessionMarks row={row} />
                      </div>
                      {!readOnly && (
                        <div className="inline-flex shrink-0 items-center gap-1.5">
                          <Button type="button" variant="outline" size="sm" disabled={actionKey === row.key} onClick={() => setPending(row)}>重置</Button>
                          {canArchiveRow(row) && (
                            <Button type="button" variant="outline" size="sm" disabled={actionKey === row.key} onClick={() => void handleArchive(row)}>归档</Button>
                          )}
                        </div>
                      )}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      {relative(row.last_active_at)} · 上下文 {formatTokens(row.context_tokens)} · {formatUsd(row.cost_usd)}
                    </p>
                  </li>
                ))}
              </ul>
              <div className="hidden overflow-x-auto sm:block">
                <table className="w-full whitespace-nowrap text-left text-sm">
                  <thead className="text-xs text-muted-foreground">
                    <tr>
                      <th scope="col" className="py-1.5 pr-3 font-normal">名称</th>
                      <th scope="col" className="py-1.5 pr-3 font-normal">类型</th>
                      <th scope="col" className="py-1.5 pr-3 font-normal">范围</th>
                      <th scope="col" className="py-1.5 pr-3 font-normal">常驻</th>
                      <th scope="col" className="py-1.5 pr-3 font-normal">最近活动</th>
                      <th scope="col" className="py-1.5 pr-3 font-normal">上下文</th>
                      <th scope="col" className="py-1.5 pr-3 font-normal">费用</th>
                      {!readOnly && <th scope="col" className="py-1.5 font-normal"><span className="sr-only">操作</span></th>}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border">
                    {activeRows.map((row) => (
                      <tr key={row.key}>
                        <td className="py-1.5 pr-3">{row.name}</td>
                        <td className="py-1.5 pr-3">{KIND[row.kind]}</td>
                        <td className="py-1.5 pr-3"><SessionMarks row={row} /></td>
                        <td className="py-1.5 pr-3">{row.resident ? "常驻" : "已回收"}</td>
                        <td className="whitespace-nowrap py-1.5 pr-3 tabular-nums">{relative(row.last_active_at)}</td>
                        <td className="py-1.5 pr-3 tabular-nums">{formatTokens(row.context_tokens)}</td>
                        <td className="py-1.5 pr-3 tabular-nums">{formatUsd(row.cost_usd)}</td>
                        {!readOnly && <td className="py-1.5 text-right">
                          <div className="inline-flex items-center gap-1.5">
                            <Button type="button" variant="outline" size="sm" disabled={actionKey === row.key} onClick={() => setPending(row)}>重置</Button>
                            {canArchiveRow(row) && (
                              <Button type="button" variant="outline" size="sm" disabled={actionKey === row.key} onClick={() => void handleArchive(row)}>归档</Button>
                            )}
                          </div>
                        </td>}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
          {archivedRows.length > 0 && (
            <div className="pt-2">
              <button
                type="button"
                aria-expanded={showArchived}
                onClick={() => setShowArchived((prev) => !prev)}
                className="text-xs font-medium text-muted-foreground hover:text-foreground transition-colors"
              >
                已归档会话 ({archivedRows.length})
              </button>
              {showArchived && (
                <ul className="mt-2 divide-y divide-border rounded-md border border-border px-3">
                  {archivedRows.map((row) => (
                    <li key={row.key} className="flex items-center justify-between gap-3 py-2 text-sm">
                      <div className="flex min-w-0 flex-wrap items-center gap-2">
                        <span className="truncate font-medium">{row.name}</span>
                        <span className="text-xs text-muted-foreground">{KIND[row.kind]}</span>
                        <Badge variant="outline">已归档</Badge>
                      </div>
                      {!readOnly && canArchiveRow(row) && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={actionKey === row.key}
                          onClick={() => void handleRestore(row)}
                        >
                          恢复
                        </Button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </>
      )}
      {!readOnly && pending && (
        <ConfirmDialog title="重置会话" onClose={() => { if (!busy) setPending(null); }}>
          <p className="text-sm">{RESET}</p>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" disabled={busy} onClick={() => setPending(null)}>取消</Button>
            <Button type="button" disabled={busy} onClick={() => void confirm()}>重置</Button>
          </div>
        </ConfirmDialog>
      )}
    </div>
  );
}
