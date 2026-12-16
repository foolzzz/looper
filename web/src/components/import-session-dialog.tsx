import { useCallback, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Copy,
  Folder,
  FolderInput,
  FolderOpen,
  GitBranch,
  Loader2,
  MessageSquare,
  RefreshCw,
  RotateCcw,
  Search,
  Terminal,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  CLI_SESSION_PROVIDERS,
  importCliSession,
  listImportableSessions,
  type CliSessionProvider,
  type ImportableCliSession,
} from "@/lib/api-session-import";
import {
  getSessionLink,
  prepareCliHandoff,
  syncImportedSession,
  type PrepareCliHandoffResult,
  type SessionLinkResult,
} from "@/lib/api-session-relay";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { formatWhen, isMissingOperation } from "@/lib/work";
import { V1Error } from "@/lib/v1";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function providerBadgeStyle(provider: CliSessionProvider): string {
  switch (provider) {
    case "claude-code":
      return "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300";
    case "codex":
      return "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300";
    case "agy":
      return "border-blue-500/30 bg-blue-500/10 text-blue-700 dark:text-blue-300";
    case "pi":
      return "border-violet-500/30 bg-violet-500/10 text-violet-700 dark:text-violet-300";
    case "grok":
      return "border-zinc-500/30 bg-zinc-500/10 text-zinc-700 dark:text-zinc-300";
  }
}

function compactPath(raw: string): string {
  if (!raw) return "";
  const parts = raw.replace(/\\/g, "/").split("/").filter(Boolean);
  if (parts.length <= 3) return raw;
  return `…/${parts.slice(-2).join("/")}`;
}

export interface ImportSessionDialogProps {
  open: boolean;
  preferredProjectId?: string | null;
  onClose: () => void;
  onImported: (managerId: string, sessionId: string) => void;
}

export function ImportSessionDialog({
  open,
  preferredProjectId = null,
  onClose,
  onImported,
}: ImportSessionDialogProps) {
  const titleId = useId();
  const { tx } = useWorkLocale();
  const [query, setQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [providerFilter, setProviderFilter] = useState<CliSessionProvider | "all">("all");
  const [scope, setScope] = useState<"all" | "project">("all");
  const [includeEphemeral, setIncludeEphemeral] = useState(false);
  const [sessions, setSessions] = useState<ImportableCliSession[]>([]);
  const [providerCounts, setProviderCounts] = useState<Partial<Record<CliSessionProvider, number>>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [syncNotice, setSyncNotice] = useState<string | null>(null);
  const [importingKey, setImportingKey] = useState<string | null>(null);
  const [syncingSessionId, setSyncingSessionId] = useState<string | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const focusTimer = window.setTimeout(() => searchInputRef.current?.focus(), 0);
    return () => window.clearTimeout(focusTimer);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, onClose]);

  useEffect(() => {
    if (!open) return;
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [open, query]);

  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    let live = true;
    setLoading(true);
    setError(null);

    listImportableSessions(
      {
        providers: providerFilter === "all" ? undefined : [providerFilter],
        project_id: scope === "project" && preferredProjectId ? preferredProjectId : undefined,
        query: debouncedQuery || undefined,
        include_ephemeral: includeEphemeral,
        limit: 60,
      },
      ctrl.signal,
    )
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setSessions(Array.isArray(res.sessions) ? res.sessions : []);
        setProviderCounts(res.provider_counts ?? {});
      })
      .catch((err) => {
        if (!live || ctrl.signal.aborted) return;
        setError(errorText(err));
      })
      .finally(() => {
        if (live && !ctrl.signal.aborted) setLoading(false);
      });

    return () => {
      live = false;
      ctrl.abort();
    };
  }, [open, providerFilter, scope, preferredProjectId, debouncedQuery, includeEphemeral, reloadNonce]);

  const handleImport = useCallback(
    async (item: ImportableCliSession, forceNew = false) => {
      const key = `${item.provider}:${item.external_id}`;
      if (importingKey) return;
      if (item.imported_session_id && !forceNew) {
        onImported("manager", item.imported_session_id);
        onClose();
        return;
      }
      setImportingKey(key);
      setError(null);
      try {
        const res = await importCliSession({
          provider: item.provider,
          external_id: item.external_id,
          manager: "manager",
          force_new: forceNew,
        });
        onImported(res.manager || "manager", res.session_id);
        onClose();
      } catch (err) {
        setError(errorText(err));
      } finally {
        setImportingKey(null);
      }
    },
    [importingKey, onImported, onClose],
  );

  const handleSyncRow = useCallback(
    async (item: ImportableCliSession) => {
      if (!item.imported_session_id || syncingSessionId) return;
      setSyncingSessionId(item.imported_session_id);
      setError(null);
      setSyncNotice(null);
      try {
        const res = await syncImportedSession(item.imported_session_id);
        setSyncNotice(
          res.appended_count > 0
            ? tx(
                `已从 ${item.provider_label} 同步 ${res.appended_count} 条新消息。`,
                `Synced ${res.appended_count} new message(s) from ${item.provider_label}.`,
              )
            : tx(
                `${item.provider_label} 会话已是最新（共 ${res.total_count} 条）。`,
                `${item.provider_label} session is already up to date (${res.total_count} total).`,
              ),
        );
        setReloadNonce((n) => n + 1);
      } catch (err) {
        setError(errorText(err));
      } finally {
        setSyncingSessionId(null);
      }
    },
    [syncingSessionId, tx],
  );

  if (!open) return null;

  const totalAcrossProviders = CLI_SESSION_PROVIDERS.reduce(
    (sum, p) => sum + (providerCounts[p.id] ?? 0),
    0,
  );

  const modal = (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[1px]"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        data-import-session-dialog=""
        className="flex max-h-[82vh] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-border bg-popover text-popover-foreground shadow-xl"
      >
        <div className="flex items-start justify-between gap-3 border-b border-border/70 px-5 py-4">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <FolderInput className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
              <h2 id={titleId} className="text-sm font-semibold">
                {tx("导入本机 CLI 会话", "Import Local CLI Session")}
              </h2>
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              {tx(
                "扫描本机 Claude Code、Codex、Agy、Pi、Grok 历史会话，一键导入对话记录并在 Looper 中跨模型无缝续聊。",
                "Discover local Claude Code, Codex, Agy, Pi, and Grok transcripts and continue them inside Looper.",
              )}
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              aria-label={tx("重新扫描", "Rescan local sessions")}
              title={tx("重新扫描", "Rescan")}
              disabled={loading}
              onClick={() => setReloadNonce((n) => n + 1)}
              className={cn(
                "flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45",
                FOCUS,
              )}
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
            </button>
            <button
              type="button"
              aria-label={tx("关闭", "Close")}
              title={tx("关闭 (Esc)", "Close (Esc)")}
              onClick={onClose}
              className={cn(
                "flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                FOCUS,
              )}
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="space-y-2.5 border-b border-border/60 bg-muted/20 px-5 py-3">
          <div className="flex items-center gap-2">
            <div className="relative flex-1">
              <Search
                className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground"
                aria-hidden="true"
              />
              <input
                ref={searchInputRef}
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={tx("搜索标题、路径、分支或首句内容…", "Filter by title, path, branch, or prompt…")}
                aria-label={tx("搜索本机 CLI 会话", "Search local CLI sessions")}
                className={cn(
                  "h-8 w-full rounded-md border border-input bg-background pl-8 pr-3 text-xs text-foreground placeholder:text-muted-foreground/75",
                  FOCUS,
                )}
              />
            </div>
            {preferredProjectId && (
              <div className="flex shrink-0 items-center rounded-md border border-border/70 bg-background p-0.5 text-[11px]">
                <button
                  type="button"
                  onClick={() => setScope("all")}
                  className={cn(
                    "rounded px-2 py-1 transition-colors",
                    scope === "all"
                      ? "bg-muted font-medium text-foreground"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {tx("全部", "All")}
                </button>
                <button
                  type="button"
                  onClick={() => setScope("project")}
                  className={cn(
                    "rounded px-2 py-1 transition-colors",
                    scope === "project"
                      ? "bg-muted font-medium text-foreground"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {tx("当前项目", "Current project")}
                </button>
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1">
              <button
                type="button"
                onClick={() => setProviderFilter("all")}
                className={cn(
                  "inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] transition-colors",
                  providerFilter === "all"
                    ? "border-primary/40 bg-primary/10 font-medium text-foreground"
                    : "border-border/70 bg-background text-muted-foreground hover:text-foreground",
                )}
              >
                <span>{tx("全部", "All")}</span>
                <span className="tabular-nums opacity-75">{totalAcrossProviders}</span>
              </button>
              {CLI_SESSION_PROVIDERS.map((p) => {
                const count = providerCounts[p.id] ?? 0;
                const active = providerFilter === p.id;
                return (
                  <button
                    key={p.id}
                    type="button"
                    onClick={() => setProviderFilter(p.id)}
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] transition-colors",
                      active
                        ? "border-primary/40 bg-primary/10 font-medium text-foreground"
                        : count === 0
                          ? "border-border/50 bg-background/50 text-muted-foreground/55 hover:text-muted-foreground"
                          : "border-border/70 bg-background text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <span>{p.label}</span>
                    <span className="tabular-nums opacity-75">{count}</span>
                  </button>
                );
              })}
            </div>

            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-muted-foreground select-none">
              <input
                type="checkbox"
                checked={includeEphemeral}
                onChange={(e) => setIncludeEphemeral(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-input accent-primary"
              />
              <span>{tx("包含临时目录", "Include ephemeral")}</span>
            </label>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="mx-5 mt-3 flex items-start justify-between gap-2 rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          >
            <span className="min-w-0 flex-1">{error}</span>
            <button
              type="button"
              aria-label={tx("关闭错误提示", "Dismiss error")}
              onClick={() => setError(null)}
              className="flex h-4 w-4 shrink-0 items-center justify-center rounded opacity-75 transition-opacity hover:bg-destructive/15 hover:opacity-100"
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        )}

        {syncNotice && !error && (
          <div
            role="status"
            data-session-sync-notice=""
            className="mx-5 mt-3 flex items-start justify-between gap-2 rounded-lg border border-success/30 bg-success/10 px-3 py-2 text-xs text-success"
          >
            <span className="min-w-0 flex-1">{syncNotice}</span>
            <button
              type="button"
              aria-label={tx("关闭同步提示", "Dismiss notice")}
              onClick={() => setSyncNotice(null)}
              className="flex h-4 w-4 shrink-0 items-center justify-center rounded opacity-75 transition-opacity hover:bg-success/15 hover:opacity-100"
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          </div>
        )}

        <div className="min-h-[220px] flex-1 overflow-y-auto overscroll-contain px-5 py-3">
          {loading && sessions.length === 0 ? (
            <div className="flex h-44 flex-col items-center justify-center gap-2 text-xs text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span>{tx("正在扫描本机 CLI 会话…", "Scanning local CLI sessions…")}</span>
            </div>
          ) : sessions.length === 0 ? (
            <div className="flex h-44 flex-col items-center justify-center gap-1.5 text-center text-xs text-muted-foreground">
              <MessageSquare className="h-5 w-5 opacity-45" aria-hidden="true" />
              <p className="font-medium text-foreground/80">
                {tx("未找到可导入的本机 CLI 会话", "No matching local CLI sessions found")}
              </p>
              <p className="max-w-sm text-[11px]">
                {tx(
                  "尝试清空筛选条件、切换 CLI 工具，或勾选「包含临时目录」。",
                  "Try clearing filters, switching provider, or enabling ephemeral directories.",
                )}
              </p>
            </div>
          ) : (
            <div className="space-y-2">
              {sessions.map((item) => {
                const key = `${item.provider}:${item.external_id}`;
                const isImporting = importingKey === key;
                const already = Boolean(item.imported_session_id);
                return (
                  <div
                    key={key}
                    data-importable-session={key}
                    className="flex items-start justify-between gap-3 rounded-lg border border-border/70 bg-background/80 p-3 transition-colors hover:border-border hover:bg-accent/25"
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span
                          className={cn(
                            "shrink-0 rounded border px-1.5 py-0 text-[10px] font-medium",
                            providerBadgeStyle(item.provider),
                          )}
                        >
                          {item.provider_label}
                        </span>
                        <span className="min-w-0 truncate text-xs font-medium text-foreground">
                          {item.title}
                        </span>
                        {already && (
                          <span className="inline-flex shrink-0 items-center gap-0.5 rounded bg-emerald-500/12 px-1.5 py-0 text-[10px] text-emerald-700 dark:text-emerald-300">
                            <CheckCircle2 className="h-2.5 w-2.5" aria-hidden="true" />
                            {tx("已导入", "Imported")}
                          </span>
                        )}
                        {item.cwd && !item.cwd_exists && (
                          <span
                            title={tx(
                              "原工作目录已删除，仍可完整导入历史对话并继续讨论",
                              "Original directory was removed; history can still be imported and continued",
                            )}
                            className="inline-flex shrink-0 items-center gap-0.5 rounded bg-amber-500/12 px-1.5 py-0 text-[10px] text-amber-700 dark:text-amber-300"
                          >
                            <AlertTriangle className="h-2.5 w-2.5" aria-hidden="true" />
                            {tx("原目录已删除", "Path removed")}
                          </span>
                        )}
                      </div>

                      {(item.first_prompt_preview || item.last_prompt_preview) && (
                        <p className="line-clamp-1 text-[11px] text-muted-foreground">
                          {item.first_prompt_preview || item.last_prompt_preview}
                        </p>
                      )}

                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted-foreground/85">
                        {item.matched_project_name && (
                          <span className="inline-flex items-center gap-1 font-medium text-foreground/75">
                            <Folder className="h-3 w-3" aria-hidden="true" />
                            {item.matched_project_name}
                          </span>
                        )}
                        {item.cwd && (
                          <span className="truncate font-mono" title={item.cwd}>
                            {compactPath(item.cwd)}
                          </span>
                        )}
                        {item.git_branch && (
                          <span className="inline-flex items-center gap-0.5 font-mono">
                            <GitBranch className="h-2.5 w-2.5" aria-hidden="true" />
                            {item.git_branch}
                          </span>
                        )}
                        <span className="tabular-nums">
                          {tx(`约 ${item.estimated_messages} 条消息`, `~${item.estimated_messages} msgs`)}
                        </span>
                        {item.last_activity_at && (
                          <span className="tabular-nums">{formatWhen(item.last_activity_at)}</span>
                        )}
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-1 pt-0.5">
                      {already ? (
                        <>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={Boolean(importingKey)}
                            onClick={() => void handleImport(item, false)}
                            className="h-7 gap-1 px-2.5 text-xs"
                          >
                            <span>{tx("打开", "Open")}</span>
                            <ArrowUpRight className="h-3 w-3" aria-hidden="true" />
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            data-sync-imported-session={item.imported_session_id ?? ""}
                            disabled={Boolean(importingKey) || Boolean(syncingSessionId)}
                            onClick={() => void handleSyncRow(item)}
                            title={tx("从原 CLI 增量同步最新消息", "Incrementally sync new messages from local CLI")}
                            className="h-7 gap-1 px-2 text-xs"
                          >
                            <RefreshCw
                              className={cn("h-3 w-3", syncingSessionId === item.imported_session_id && "animate-spin")}
                              aria-hidden="true"
                            />
                            <span>{tx("同步", "Sync")}</span>
                          </Button>
                          <button
                            type="button"
                            aria-label={tx(`重新导入 ${item.title}`, `Re-import ${item.title}`)}
                            title={tx("作为新会话重新导入", "Re-import as new session")}
                            disabled={Boolean(importingKey)}
                            onClick={() => void handleImport(item, true)}
                            className={cn(
                              "flex h-7 w-7 items-center justify-center rounded-md border border-border/70 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45",
                              FOCUS,
                            )}
                          >
                            {isImporting ? (
                              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                            ) : (
                              <RotateCcw className="h-3 w-3" aria-hidden="true" />
                            )}
                          </button>
                        </>
                      ) : (
                        <Button
                          type="button"
                          size="sm"
                          variant="default"
                          disabled={Boolean(importingKey)}
                          onClick={() => void handleImport(item, false)}
                          className="h-7 gap-1.5 px-3 text-xs"
                        >
                          {isImporting && <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />}
                          <span>{tx("导入", "Import")}</span>
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );

  return typeof document !== "undefined" ? createPortal(modal, document.body) : modal;
}

const HANDOFF_PROVIDER_ORDER: readonly { id: CliSessionProvider; label: string }[] = [
  { id: "agy", label: "Agy" },
  { id: "codex", label: "Codex" },
  { id: "claude-code", label: "Claude Code" },
  { id: "grok", label: "Grok" },
  { id: "pi", label: "Pi" },
];

async function copyClipboardText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below.
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  } catch {
    return false;
  }
}

function desktopOpenPathBridge(): ((targetPath: string, appId?: string) => Promise<unknown> | unknown) | null {
  if (typeof window === "undefined") return null;
  const desktop = (window as unknown as {
    looperDesktop?: { openPath?: (targetPath: string, appId?: string) => Promise<unknown> | unknown };
  }).looperDesktop;
  return typeof desktop?.openPath === "function" ? desktop.openPath : null;
}

export interface CliSessionRelayBarProps {
  sessionId: string;
  projectId?: string | null;
  onSynced?: () => void;
}

export function CliSessionRelayBar({
  sessionId,
  projectId = null,
  onSynced,
}: CliSessionRelayBarProps) {
  const { tx } = useWorkLocale();
  const [link, setLink] = useState<SessionLinkResult | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [syncStatus, setSyncStatus] = useState("");
  const [syncError, setSyncError] = useState("");
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [selectedProvider, setSelectedProvider] = useState<CliSessionProvider>("claude-code");
  const [handoff, setHandoff] = useState<PrepareCliHandoffResult | null>(null);
  const [handoffLoading, setHandoffLoading] = useState(false);
  const [handoffError, setHandoffError] = useState("");
  const [handoffRetryNonce, setHandoffRetryNonce] = useState(0);
  const [copiedField, setCopiedField] = useState<"command" | "prompt" | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setLink(null);
    setSyncStatus("");
    setSyncError("");
    setPopoverOpen(false);
    setHandoff(null);
    setHandoffError("");
    setCopiedField(null);
    const trimmed = sessionId.trim();
    if (!trimmed) return;
    const ctrl = new AbortController();
    let live = true;
    getSessionLink(trimmed, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setLink(res);
        if (res.linked && res.provider) {
          setSelectedProvider(res.provider);
        }
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        // Gracefully ignore 404/403 or unsupported server versions.
        if (
          err instanceof V1Error
          && (err.status === 404 || err.status === 403 || isMissingOperation(err))
        ) {
          return;
        }
      });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [sessionId]);

  useEffect(() => {
    if (!popoverOpen) return;
    const onPointerDown = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node | null)) {
        setPopoverOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setPopoverOpen(false);
      }
    };
    window.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [popoverOpen]);

  const generateHandoff = useCallback(
    async (provider: CliSessionProvider, signal?: AbortSignal) => {
      const trimmed = sessionId.trim();
      if (!trimmed) return;
      setHandoffLoading(true);
      setHandoffError("");
      setCopiedField(null);
      try {
        const res = await prepareCliHandoff(
          {
            session_id: trimmed,
            provider,
            project_id: projectId,
          },
          signal,
        );
        if (signal?.aborted) return;
        setHandoff(res);
      } catch (err: unknown) {
        if (signal?.aborted) return;
        setHandoff(null);
        setHandoffError(errorText(err));
      } finally {
        if (!signal?.aborted) setHandoffLoading(false);
      }
    },
    [sessionId, projectId],
  );

  useEffect(() => {
    if (!popoverOpen) return;
    const ctrl = new AbortController();
    void generateHandoff(selectedProvider, ctrl.signal);
    return () => ctrl.abort();
  }, [popoverOpen, selectedProvider, handoffRetryNonce, generateHandoff]);

  const handleSync = useCallback(async () => {
    if (syncing || !sessionId.trim()) return;
    setSyncing(true);
    setSyncStatus("");
    setSyncError("");
    try {
      const res = await syncImportedSession(sessionId.trim());
      setLink((prev) => (prev
        ? {
            ...prev,
            imported_count: res.total_count,
            upstream_total_count: res.total_count,
            has_upstream_updates: false,
          }
        : prev));
      setSyncStatus(
        res.appended_count > 0
          ? tx(`已同步 +${res.appended_count}`, `Synced +${res.appended_count}`)
          : tx("已是最新", "Up to date"),
      );
      onSynced?.();
    } catch (err: unknown) {
      setSyncError(errorText(err));
    } finally {
      setSyncing(false);
    }
  }, [onSynced, sessionId, syncing, tx]);

  const handleCopy = useCallback(async (field: "command" | "prompt", text: string) => {
    const ok = await copyClipboardText(text);
    if (ok) {
      setCopiedField(field);
      window.setTimeout(() => {
        setCopiedField((cur) => (cur === field ? null : cur));
      }, 1800);
    }
  }, []);

  if (!sessionId.trim()) return null;

  const openPath = desktopOpenPathBridge();
  const delta = link?.linked ? Math.max(0, link.upstream_total_count - link.imported_count) : 0;

  return (
    <div
      ref={containerRef}
      data-cli-session-relay-bar=""
      className="relative flex flex-wrap items-center justify-end gap-1.5 text-[11px]"
    >
      {link?.linked && link.provider && (
        <span
          data-cli-origin-badge={link.provider}
          className="inline-flex items-center gap-1 rounded-full border border-border bg-muted/60 px-2 py-0.5 font-medium text-foreground"
        >
          <span>{tx(`来自 ${link.provider_label ?? link.provider}`, `From ${link.provider_label ?? link.provider}`)}</span>
        </span>
      )}

      {link?.linked && link.has_upstream_updates && (
        <button
          type="button"
          data-cli-sync-updates=""
          disabled={syncing}
          onClick={() => void handleSync()}
          className={cn(
            "inline-flex h-6 items-center gap-1 rounded-full border border-success/40 bg-success/10 px-2 font-medium text-success transition-colors hover:bg-success/20 disabled:opacity-50",
            FOCUS,
          )}
        >
          <RefreshCw className={cn("h-3 w-3", syncing && "animate-spin")} aria-hidden="true" />
          <span>{tx(`同步 (+${delta || 1})`, `Sync (+${delta || 1})`)}</span>
        </button>
      )}

      {syncStatus && !syncError && (
        <span role="status" data-cli-sync-status="" className="text-[11px] text-muted-foreground">
          {syncStatus}
        </span>
      )}

      {syncError && (
        <span
          role="alert"
          data-cli-sync-error=""
          className="inline-flex items-center gap-1 rounded-full border border-destructive/30 bg-destructive/10 px-2 py-0.5 text-[11px] text-destructive"
        >
          <span>{syncError}</span>
          <button
            type="button"
            aria-label={tx("关闭同步错误", "Dismiss sync error")}
            onClick={() => setSyncError("")}
            className="flex h-3.5 w-3.5 items-center justify-center rounded-full hover:bg-destructive/15"
          >
            <X className="h-2.5 w-2.5" aria-hidden="true" />
          </button>
        </span>
      )}

      <button
        type="button"
        data-cli-handoff-trigger=""
        aria-expanded={popoverOpen}
        aria-haspopup="dialog"
        onClick={() => setPopoverOpen((prev) => !prev)}
        className={cn(
          "inline-flex h-6 items-center gap-1 rounded-full border border-border/80 bg-background/80 px-2.5 font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
          popoverOpen && "border-primary/40 bg-primary/10 text-foreground",
          FOCUS,
        )}
      >
        <Terminal className="h-3 w-3" aria-hidden="true" />
        <span>{tx("CLI 续接", "Continue in CLI")}</span>
      </button>

      {popoverOpen && (
        <div
          role="dialog"
          aria-label={tx("在本地 CLI 中继续会话", "Continue session in local CLI")}
          data-cli-handoff-popover=""
          className="absolute right-0 top-8 z-40 w-[22rem] max-w-[92vw] space-y-2.5 rounded-xl border border-border bg-popover p-3 text-xs text-popover-foreground shadow-lg"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold text-foreground">
              {tx("在本地 CLI 续接对话", "Continue in Local CLI")}
            </span>
            <button
              type="button"
              aria-label={tx("关闭", "Close")}
              onClick={() => setPopoverOpen(false)}
              className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>

          <div className="flex flex-wrap gap-1" role="group" aria-label={tx("选择目标 CLI", "Choose target CLI")}>
            {HANDOFF_PROVIDER_ORDER.map((item) => {
              const active = selectedProvider === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  data-handoff-provider={item.id}
                  aria-pressed={active}
                  onClick={() => setSelectedProvider(item.id)}
                  className={cn(
                    "rounded-full border px-2 py-0.5 text-[11px] transition-colors",
                    active
                      ? "border-primary/50 bg-primary/12 font-medium text-foreground"
                      : "border-border/70 bg-background text-muted-foreground hover:text-foreground",
                  )}
                >
                  {item.label}
                </button>
              );
            })}
          </div>

          {handoffLoading ? (
            <div className="flex items-center gap-2 py-3 text-muted-foreground">
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              <span>{tx("正在生成交接文件与命令…", "Preparing handoff brief and command…")}</span>
            </div>
          ) : handoffError ? (
            <div
              role="alert"
              data-cli-handoff-error=""
              className="space-y-2 rounded-md border border-destructive/30 bg-destructive/10 px-2.5 py-2 text-[11px] text-destructive"
            >
              <div className="flex items-start justify-between gap-2">
                <span className="min-w-0 flex-1">{handoffError}</span>
                <button
                  type="button"
                  aria-label={tx("关闭错误提示", "Dismiss error")}
                  onClick={() => setHandoffError("")}
                  className="flex h-4 w-4 shrink-0 items-center justify-center rounded opacity-75 hover:bg-destructive/15 hover:opacity-100"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              </div>
              <div className="flex justify-end">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  data-cli-handoff-retry=""
                  onClick={() => setHandoffRetryNonce((n) => n + 1)}
                  className="h-6 gap-1 border-destructive/30 px-2 text-[11px] text-destructive hover:bg-destructive/15"
                >
                  <RefreshCw className="h-3 w-3" aria-hidden="true" />
                  <span>{tx("重试", "Retry")}</span>
                </Button>
              </div>
            </div>
          ) : handoff ? (
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-1.5 text-[10px]">
                <span className="rounded bg-primary/10 px-1.5 py-0.5 font-medium text-primary">
                  {handoff.is_native_resume
                    ? tx("原生会话续接", "Native resume")
                    : tx("跨 CLI 交接", "Cross-CLI handoff")}
                </span>
                {!handoff.cwd_exists && (
                  <span className="rounded bg-warning/15 px-1.5 py-0.5 text-warning">
                    {tx("目录不存在", "Directory missing")}
                  </span>
                )}
              </div>

              <div className="space-y-1">
                <div className="flex items-center justify-between text-[10px] text-muted-foreground">
                  <span>{tx("终端命令", "Shell command")}</span>
                  <button
                    type="button"
                    data-copy-cli-command=""
                    onClick={() => void handleCopy("command", handoff.command)}
                    className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-foreground/85 hover:bg-accent"
                  >
                    {copiedField === "command" ? (
                      <Check className="h-3 w-3 text-success" aria-hidden="true" />
                    ) : (
                      <Copy className="h-3 w-3" aria-hidden="true" />
                    )}
                    <span>{copiedField === "command" ? tx("已复制", "Copied") : tx("复制命令", "Copy command")}</span>
                  </button>
                </div>
                <pre
                  data-cli-handoff-command=""
                  className="overflow-x-auto rounded-md border border-border/70 bg-muted/40 px-2 py-1.5 font-mono text-[11px] text-foreground"
                >
                  {handoff.command}
                </pre>
              </div>

              <div className="space-y-1">
                <div className="flex items-center justify-between text-[10px] text-muted-foreground">
                  <span>{tx("交接提示词", "Handoff prompt")}</span>
                  <button
                    type="button"
                    data-copy-cli-prompt=""
                    onClick={() => void handleCopy("prompt", handoff.handoff_prompt)}
                    className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-foreground/85 hover:bg-accent"
                  >
                    {copiedField === "prompt" ? (
                      <Check className="h-3 w-3 text-success" aria-hidden="true" />
                    ) : (
                      <Copy className="h-3 w-3" aria-hidden="true" />
                    )}
                    <span>{copiedField === "prompt" ? tx("已复制", "Copied") : tx("复制提示词", "Copy prompt")}</span>
                  </button>
                </div>
                <p
                  data-cli-handoff-prompt=""
                  className="rounded-md border border-border/70 bg-muted/30 px-2 py-1.5 text-[11px] leading-relaxed text-muted-foreground"
                >
                  {handoff.handoff_prompt}
                </p>
              </div>

              {openPath && handoff.cwd && (
                <div className="flex justify-end pt-0.5">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    data-open-cli-folder=""
                    onClick={() => void openPath(handoff.cwd)}
                    className="h-6 gap-1 px-2 text-[11px]"
                  >
                    <FolderOpen className="h-3 w-3" aria-hidden="true" />
                    <span>{tx("打开目录", "Open folder")}</span>
                  </Button>
                </div>
              )}
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}
