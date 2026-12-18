import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRightLeft,
  CheckCircle2,
  Clock,
  ExternalLink,
  Languages,
  Loader2,
  PauseCircle,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import {
  formatPoolRotationTooltip,
  resolvePoolRotationState,
  type PoolRotationState,
} from "@/components/work-account-switcher";
import {
  clearPoolCooldown,
  fetchProviderPoolAccounts,
  pollPoolUsage,
  type ProviderPoolAccount,
  type ProviderPoolWindow,
} from "@/lib/api";
import { applyLocale, useWorkLocale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { cn } from "@/lib/utils";

const POOL_POLL_INTERVAL_MS = 60_000;

export type PoolRuntimeType = ProviderPoolAccount["runtime_type"];
export type QuotaTone = "healthy" | "warning" | "critical";

const RUNTIME_ORDER: readonly { runtime: PoolRuntimeType; label: string }[] = [
  { runtime: "agy", label: "AGY" },
  { runtime: "claude-code", label: "Claude" },
  { runtime: "codex", label: "Codex" },
  { runtime: "grok", label: "Grok" },
];

export interface RuntimeQuotaSummary {
  runtime: PoolRuntimeType;
  label: string;
  accounts: ProviderPoolAccount[];
  remainingPct: number | null;
  tone: QuotaTone;
  coolingDownCount: number;
  allSignedOut: boolean;
  rotation: PoolRotationState;
}

export function windowRemainingPct(win: ProviderPoolWindow): number | null {
  if (win.utilization !== null && Number.isFinite(win.utilization)) {
    const clamped = Math.max(0, Math.min(1, win.utilization));
    return 100 - Math.round(clamped * 100);
  }
  if (win.status === "rejected") {
    return 0;
  }
  return null;
}

export function windowUsedPct(win: ProviderPoolWindow): number | null {
  if (win.utilization !== null && Number.isFinite(win.utilization)) {
    const clamped = Math.max(0, Math.min(1, win.utilization));
    return Math.round(clamped * 100);
  }
  if (win.status === "rejected") {
    return 100;
  }
  return null;
}

export function accountLowestRemainingPct(account: ProviderPoolAccount): number | null {
  let lowest: number | null = null;
  for (const win of account.windows) {
    const rem = windowRemainingPct(win);
    if (rem === null) continue;
    lowest = lowest === null ? rem : Math.min(lowest, rem);
  }
  return lowest;
}

export function formatQuotaWindowName(win: ProviderPoolWindow): string {
  return win.window_name
    .replace(/^(agy|claude|codex|grok)_/, "")
    .replaceAll("_", " ");
}

function sortPoolAccounts(accounts: ProviderPoolAccount[]): ProviderPoolAccount[] {
  return [...accounts].sort((a, b) => {
    if (a.priority !== b.priority) return a.priority - b.priority;
    return (a.label || a.account_id).localeCompare(b.label || b.account_id);
  });
}

export function summarizeRuntimePools(accounts: ProviderPoolAccount[]): RuntimeQuotaSummary[] {
  const byRuntime = new Map<PoolRuntimeType, ProviderPoolAccount[]>();
  for (const account of accounts) {
    const bucket = byRuntime.get(account.runtime_type);
    if (bucket) bucket.push(account);
    else byRuntime.set(account.runtime_type, [account]);
  }

  const summaries: RuntimeQuotaSummary[] = [];
  for (const { runtime, label } of RUNTIME_ORDER) {
    const rows = byRuntime.get(runtime);
    if (!rows || rows.length === 0) continue;

    const sorted = sortPoolAccounts(rows);
    const activeRows = sorted.filter((a) => a.status === "active");
    const readyRows = activeRows.filter((a) => a.cooldowns.length === 0);
    const coolingDownCount = activeRows.filter((a) => a.cooldowns.length > 0).length;
    const allSignedOut = sorted.every((a) => a.status === "signed_out");

    const headroomPool = readyRows.length > 0 ? readyRows : activeRows;
    let bestRemaining: number | null = null;
    for (const acc of headroomPool) {
      const rem = accountLowestRemainingPct(acc);
      if (rem === null) continue;
      bestRemaining = bestRemaining === null ? rem : Math.max(bestRemaining, rem);
    }

    let tone: QuotaTone;
    if (allSignedOut || bestRemaining === 0) {
      tone = "critical";
    } else if (
      activeRows.length === 0 ||
      coolingDownCount > 0 ||
      (bestRemaining !== null && bestRemaining <= 30)
    ) {
      tone = "warning";
    } else {
      tone = "healthy";
    }

    const rotation = resolvePoolRotationState(sorted, null);

    summaries.push({
      runtime,
      label,
      accounts: sorted,
      remainingPct: bestRemaining,
      tone,
      coolingDownCount,
      allSignedOut,
      rotation,
    });
  }
  return summaries;
}

const DOT_TONE_CLASS: Record<QuotaTone, string> = {
  healthy: "bg-success",
  warning: "bg-warning",
  critical: "bg-destructive",
};

function mergeAccounts(
  current: ProviderPoolAccount[],
  updates: ProviderPoolAccount[],
): ProviderPoolAccount[] {
  if (updates.length === 0) return current;
  const byId = new Map(current.map((item) => [item.account_id, item]));
  for (const item of updates) {
    byId.set(item.account_id, item);
  }
  return [...byId.values()];
}

function StatusBadge({
  account,
  tx,
}: {
  account: ProviderPoolAccount;
  tx: (zh: string, en: string) => string;
}) {
  if (account.status === "signed_out") {
    return (
      <Badge variant="destructive" className="h-4 gap-1 px-1.5 py-0 text-[10px] leading-none">
        <AlertTriangle className="h-2.5 w-2.5" aria-hidden="true" />
        {tx("需重新登录", "Sign-in required")}
      </Badge>
    );
  }
  if (account.status === "paused") {
    return (
      <Badge variant="outline" className="h-4 gap-1 px-1.5 py-0 text-[10px] leading-none">
        <PauseCircle className="h-2.5 w-2.5" aria-hidden="true" />
        {tx("已暂停", "Paused")}
      </Badge>
    );
  }
  if (account.cooldowns.length > 0) {
    return (
      <Badge variant="warning" className="h-4 gap-1 px-1.5 py-0 text-[10px] leading-none">
        <Clock className="h-2.5 w-2.5" aria-hidden="true" />
        {tx("冷却中", "Cooling down")}
      </Badge>
    );
  }
  return (
    <Badge variant="outline" className="h-4 gap-1 px-1.5 py-0 text-[10px] leading-none text-foreground">
      <CheckCircle2 className="h-2.5 w-2.5 text-success" aria-hidden="true" />
      {tx("活跃", "Active")}
    </Badge>
  );
}

export function WorkStatusBar() {
  const { locale, tx } = useWorkLocale();
  const waitingGates = useWaitingGates();

  const [accounts, setAccounts] = useState<ProviderPoolAccount[]>([]);
  const [openRuntime, setOpenRuntime] = useState<PoolRuntimeType | null>(null);
  const [globalRefreshing, setGlobalRefreshing] = useState(false);
  const [busyAccountIds, setBusyAccountIds] = useState<Record<string, boolean>>({});
  const [popoverError, setPopoverError] = useState<string | null>(null);

  const leftClusterRef = useRef<HTMLDivElement>(null);
  const aliveRef = useRef(true);

  useEffect(() => {
    aliveRef.current = true;
    const stop = startRealtimeTopic(["system.changed"], async (signal) => {
      try {
        const list = await fetchProviderPoolAccounts(undefined, signal);
        if (aliveRef.current && !signal.aborted && Array.isArray(list)) {
          setAccounts(list);
        }
      } catch {
        // Silently degrade when pool is empty, unauthenticated, or endpoint is unavailable.
      }
    }, { fallbackPollMs: POOL_POLL_INTERVAL_MS });

    return () => {
      aliveRef.current = false;
      stop();
    };
  }, []);

  const summaries = useMemo(() => summarizeRuntimePools(accounts), [accounts]);
  const activeSummary = useMemo(
    () => (openRuntime ? summaries.find((s) => s.runtime === openRuntime) ?? null : null),
    [openRuntime, summaries],
  );

  // Close popover if the selected runtime disappears after refresh.
  useEffect(() => {
    if (openRuntime && !activeSummary) {
      setOpenRuntime(null);
    }
  }, [activeSummary, openRuntime]);

  // Close popover on click outside or Escape key.
  useEffect(() => {
    if (!openRuntime) return;
    const onMouseDown = (event: MouseEvent) => {
      const target = event.target as Node | null;
      if (target && leftClusterRef.current?.contains(target)) return;
      setOpenRuntime(null);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpenRuntime(null);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onMouseDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [openRuntime]);

  const setAccountBusy = useCallback((accountId: string, busy: boolean) => {
    setBusyAccountIds((prev) => {
      if (busy) return { ...prev, [accountId]: true };
      const next = { ...prev };
      delete next[accountId];
      return next;
    });
  }, []);

  const handleGlobalRefresh = useCallback(async () => {
    if (globalRefreshing) return;
    setGlobalRefreshing(true);
    setPopoverError(null);
    try {
      const updated = await pollPoolUsage({});
      if (aliveRef.current && Array.isArray(updated)) {
        setAccounts(updated);
      }
    } catch {
      // Silently recover on refresh errors.
    } finally {
      if (aliveRef.current) setGlobalRefreshing(false);
    }
  }, [globalRefreshing]);

  const handleAccountRefresh = useCallback(
    async (accountId: string) => {
      if (busyAccountIds[accountId]) return;
      setAccountBusy(accountId, true);
      setPopoverError(null);
      try {
        const updated = await pollPoolUsage({ account_id: accountId });
        if (!aliveRef.current) return;
        if (Array.isArray(updated) && updated.length > 0) {
          setAccounts((prev) => mergeAccounts(prev, updated));
        } else {
          const fresh = await fetchProviderPoolAccounts();
          if (aliveRef.current && Array.isArray(fresh)) setAccounts(fresh);
        }
      } catch {
        if (aliveRef.current) {
          setPopoverError(tx("刷新配额失败，请稍后重试", "Failed to refresh quota. Try again."));
        }
      } finally {
        if (aliveRef.current) setAccountBusy(accountId, false);
      }
    },
    [busyAccountIds, setAccountBusy, tx],
  );

  const handleClearCooldown = useCallback(
    async (accountId: string) => {
      if (busyAccountIds[accountId]) return;
      setAccountBusy(accountId, true);
      setPopoverError(null);
      try {
        const updated = await clearPoolCooldown(accountId);
        if (aliveRef.current && updated) {
          setAccounts((prev) => mergeAccounts(prev, [updated]));
        }
      } catch {
        if (aliveRef.current) {
          setPopoverError(tx("解除冷却失败，请稍后重试", "Failed to clear cooldown. Try again."));
        }
      } finally {
        if (aliveRef.current) setAccountBusy(accountId, false);
      }
    },
    [busyAccountIds, setAccountBusy, tx],
  );

  const handleOpenProvidersSettings = useCallback(() => {
    setOpenRuntime(null);
    window.location.hash = "#settings/providers";
  }, []);

  const handleOpenGates = useCallback(() => {
    window.location.hash = "#work/view/gates";
  }, []);

  const handleToggleLocale = useCallback(() => {
    applyLocale(locale === "zh" ? "en" : "zh");
  }, [locale]);

  return (
    <footer
      role="contentinfo"
      aria-label={tx("全局状态栏", "Global status bar")}
      data-work-status-bar=""
      className="relative z-20 flex h-7 shrink-0 items-center justify-between gap-2 border-t border-border/70 bg-background/95 px-2.5 text-[11px] text-muted-foreground select-none"
    >
      {/* Left cluster: Pooled OAuth Quota Headroom Pills + Upward Popover */}
      <div ref={leftClusterRef} className="relative flex min-w-0 flex-1 items-center gap-1">
        <div className="flex min-w-0 items-center gap-1 overflow-x-auto overscroll-x-contain">
          {summaries.map((summary) => {
            const isOpen = openRuntime === summary.runtime;
            const pctText = summary.remainingPct === null ? "—" : `${summary.remainingPct}%`;
            const toneDesc =
              summary.tone === "critical"
                ? tx("配额耗尽或未登录", "Quota exhausted or signed out")
                : summary.tone === "warning"
                  ? tx("配额偏低或冷却中", "Low quota or cooling down")
                  : tx("配额健康", "Quota healthy");

            const { rotation } = summary;
            const activeAccount = rotation.activeAccount;
            const rotationTooltip = formatPoolRotationTooltip(rotation, tx, summary.label);
            const showRotationPill = Boolean(
              activeAccount
              && (
                rotation.mode === "rotated"
                || summary.accounts.length >= 2
                || Boolean(activeAccount.last_used_at)
              ),
            );

            return (
              <div key={summary.runtime} className="inline-flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  data-quota-pill={summary.runtime}
                  data-status-tone={summary.tone}
                  aria-expanded={isOpen}
                  aria-haspopup="dialog"
                  aria-label={`${summary.label} ${pctText} · ${toneDesc}`}
                  title={rotationTooltip || `${summary.label} ${pctText} · ${toneDesc}`}
                  onClick={() => {
                    setPopoverError(null);
                    setOpenRuntime((prev) => (prev === summary.runtime ? null : summary.runtime));
                  }}
                  className={cn(
                    "inline-flex h-5 shrink-0 items-center gap-1.5 rounded-md px-1.5 font-medium tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                    isOpen
                      ? "bg-muted text-foreground"
                      : "text-foreground/85 hover:bg-accent hover:text-foreground",
                  )}
                >
                  <span
                    aria-hidden="true"
                    className={cn("h-1.5 w-1.5 shrink-0 rounded-full", DOT_TONE_CLASS[summary.tone])}
                  />
                  <span>{summary.label}</span>
                  <span className="text-muted-foreground">{pctText}</span>
                </button>
                {showRotationPill && activeAccount && (
                  <button
                    type="button"
                    data-account-rotation-pill={summary.runtime}
                    data-rotation-mode={rotation.mode}
                    aria-label={rotationTooltip}
                    title={rotationTooltip}
                    onClick={() => {
                      setPopoverError(null);
                      setOpenRuntime((prev) => (prev === summary.runtime ? null : summary.runtime));
                    }}
                    className={cn(
                      "inline-flex h-4 max-w-[7rem] shrink-0 items-center gap-1 rounded-full border px-1.5 text-[10px] font-medium transition-opacity duration-200 motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                      rotation.mode === "rotated"
                        ? "border-warning/35 bg-warning/10 text-warning hover:bg-warning/15"
                        : "border-border/60 bg-muted/40 text-muted-foreground hover:bg-accent hover:text-foreground",
                    )}
                  >
                    <ArrowRightLeft className="h-2.5 w-2.5 shrink-0 opacity-80" aria-hidden="true" />
                    <span className="truncate">{activeAccount.label || activeAccount.account_id}</span>
                  </button>
                )}
              </div>
            );
          })}
        </div>

        {activeSummary && (
          <div
            role="dialog"
            aria-label={tx(`${activeSummary.label} 配额详情`, `${activeSummary.label} quota details`)}
            data-quota-popover={activeSummary.runtime}
            className="absolute bottom-full left-0 z-30 mb-1.5 w-80 max-w-[calc(100vw-1rem)] rounded-lg border border-border bg-popover p-2.5 text-xs text-popover-foreground shadow-lg"
          >
            <div className="mb-2 flex items-center justify-between gap-2 border-b border-border/70 pb-1.5">
              <div className="flex items-center gap-1.5 font-semibold text-foreground">
                <span
                  aria-hidden="true"
                  className={cn("h-2 w-2 rounded-full", DOT_TONE_CLASS[activeSummary.tone])}
                />
                <span>{tx(`${activeSummary.label} 账号池`, `${activeSummary.label} Pool`)}</span>
                <span className="font-normal text-muted-foreground">
                  ({activeSummary.accounts.length})
                </span>
              </div>
              <button
                type="button"
                aria-label={tx("关闭配额详情", "Close quota details")}
                onClick={() => setOpenRuntime(null)}
                className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>

            {popoverError && (
              <p role="alert" className="mb-2 rounded bg-destructive/10 px-2 py-1 text-[11px] text-destructive">
                {popoverError}
              </p>
            )}

            <div className="max-h-72 space-y-2 overflow-y-auto pr-0.5">
              {activeSummary.accounts.map((account) => {
                const isBusy = !!busyAccountIds[account.account_id];
                const displayName = account.label || account.email_hint || account.account_id;
                const showHint = !!account.email_hint && account.email_hint !== displayName;
                const isCoolingDown = account.cooldowns.length > 0;

                return (
                  <div
                    key={account.account_id}
                    data-pool-account={account.account_id}
                    className="rounded-md border border-border/70 bg-background/60 p-2"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="truncate font-medium text-foreground">{displayName}</span>
                          {activeSummary.accounts.length >= 2 && activeSummary.rotation.activeAccount?.account_id === account.account_id && (
                            <Badge variant="outline" className="h-4 border-primary/35 bg-primary/10 px-1.5 py-0 text-[10px] leading-none text-primary">
                              {activeSummary.rotation.mode === "rotated"
                                ? tx("已轮转使用", "Rotated active")
                                : tx("当前使用", "Active in pool")}
                            </Badge>
                          )}
                          <StatusBadge account={account} tx={tx} />
                        </div>
                        {showHint && (
                          <div className="truncate text-[11px] text-muted-foreground">
                            {account.email_hint}
                          </div>
                        )}
                      </div>

                      <div className="flex shrink-0 items-center gap-1">
                        {isCoolingDown && (
                          <button
                            type="button"
                            disabled={isBusy}
                            data-clear-cooldown={account.account_id}
                            onClick={() => void handleClearCooldown(account.account_id)}
                            title={tx("解除冷却", "Clear cooldown")}
                            className="inline-flex h-6 items-center gap-1 rounded border border-warning/40 bg-warning/10 px-1.5 text-[10px] font-medium text-warning transition-colors hover:bg-warning/20 disabled:opacity-50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                          >
                            <RotateCcw className="h-2.5 w-2.5" aria-hidden="true" />
                            <span>{tx("解除冷却", "Clear cooldown")}</span>
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={isBusy}
                          data-refresh-account={account.account_id}
                          onClick={() => void handleAccountRefresh(account.account_id)}
                          aria-label={tx(`刷新 ${displayName} 配额`, `Refresh ${displayName} quota`)}
                          title={tx("刷新配额", "Refresh quota")}
                          className="inline-flex h-6 w-6 items-center justify-center rounded border border-border/70 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          {isBusy ? (
                            <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                          ) : (
                            <RefreshCw className="h-3 w-3" aria-hidden="true" />
                          )}
                        </button>
                      </div>
                    </div>

                    {account.windows.length > 0 ? (
                      <div className="mt-2 space-y-1.5">
                        {account.windows.map((win) => {
                          const rem = windowRemainingPct(win);
                          const used = windowUsedPct(win);
                          const barClass =
                            rem === 0 || win.status === "rejected"
                              ? "bg-destructive"
                              : (rem !== null && rem <= 30) || win.status === "warning"
                                ? "bg-warning"
                                : "bg-success";

                          return (
                            <div key={`${win.quota_group}:${win.window_name}`} className="space-y-0.5">
                              <div className="flex items-center justify-between gap-2 text-[11px]">
                                <span className="truncate capitalize text-foreground/90">
                                  {formatQuotaWindowName(win)}
                                </span>
                                <span className="shrink-0 tabular-nums text-muted-foreground">
                                  {rem === null || used === null
                                    ? tx("未采集", "Unknown")
                                    : tx(
                                        `剩余 ${rem}% (${used}% used)`,
                                        `${rem}% left (${used}% used)`,
                                      )}
                                </span>
                              </div>
                              <div
                                role="progressbar"
                                aria-label={formatQuotaWindowName(win)}
                                aria-valuenow={rem ?? 0}
                                aria-valuemin={0}
                                aria-valuemax={100}
                                className="h-1 w-full overflow-hidden rounded-full bg-muted"
                              >
                                <div
                                  className={cn("h-full transition-all duration-200", barClass)}
                                  style={{ width: `${rem ?? 0}%` }}
                                />
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      <p className="mt-1.5 text-[11px] text-muted-foreground">
                        {tx("尚未采集配额窗口", "No quota windows polled yet")}
                      </p>
                    )}
                  </div>
                );
              })}
            </div>

            <div className="mt-2 flex items-center justify-end border-t border-border/70 pt-1.5">
              <button
                type="button"
                data-open-providers-settings=""
                onClick={handleOpenProvidersSettings}
                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium text-primary transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <span>{tx("管理账号池", "Manage provider pool")}</span>
                <ExternalLink className="h-3 w-3" aria-hidden="true" />
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Right cluster: Live Pulse & Quick Controls */}
      <div className="flex shrink-0 items-center gap-1">
        {waitingGates !== null && waitingGates > 0 && (
          <button
            type="button"
            data-waiting-gates-pill=""
            onClick={handleOpenGates}
            aria-label={tx(`查看 ${waitingGates} 个待审批关卡`, `View ${waitingGates} waiting gates`)}
            className="inline-flex h-5 items-center gap-1 rounded-md border border-warning/40 bg-warning/15 px-1.5 font-medium tabular-nums text-warning transition-colors hover:bg-warning/25 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <ShieldAlert className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span>{tx(`待审批 ${waitingGates}`, `Gates ${waitingGates}`)}</span>
          </button>
        )}

        {accounts.length > 0 && (
          <button
            type="button"
            data-global-quota-refresh=""
            disabled={globalRefreshing}
            onClick={() => void handleGlobalRefresh()}
            aria-label={tx("刷新全部配额", "Refresh all quotas")}
            title={tx("刷新全部配额", "Refresh all quotas")}
            className="inline-flex h-5 w-5 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <RefreshCw
              className={cn("h-3 w-3", globalRefreshing && "animate-spin")}
              aria-hidden="true"
            />
          </button>
        )}

        <button
          type="button"
          data-status-locale-toggle=""
          onClick={handleToggleLocale}
          aria-label={tx("当前语言：中文，点击切换至 English", "Language: English, click to switch to 中文")}
          title={tx("切换至 English", "Switch to 中文")}
          className="inline-flex h-5 items-center gap-1 rounded-md px-1.5 font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <Languages className="h-3 w-3 shrink-0 opacity-80" aria-hidden="true" />
          <span>{locale === "zh" ? "中文" : "EN"}</span>
        </button>
      </div>
    </footer>
  );
}
