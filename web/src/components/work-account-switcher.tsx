import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRightLeft,
  Camera,
  Check,
  CheckCircle2,
  ChevronDown,
  Copy,
  ExternalLink,
  KeyRound,
  Loader2,
  LogIn,
  UserCircle2,
  X,
} from "lucide-react";
import {
  HOST_LOGIN_ACCOUNT_ID,
  fetchProviderPoolAccounts,
  getCachedProviderPoolModes,
  getSessionPoolAccount,
  importHostPoolAccount,
  pinSessionPoolAccount,
  pollPoolOAuthLogin,
  startPoolOAuthLogin,
  type PoolOAuthJobState,
  type ProviderOAuthMode,
  type ProviderPoolAccount,
} from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const POOL_RUNTIMES = new Set(["agy", "claude-code", "codex", "grok"]);

export interface WorkAccountSwitcherProps {
  /** Session key to bind/pin an OAuth login account to (e.g. `manager:main` or `manager:op-...`). */
  sessionKey?: string;
  /** Optional active OAuth provider id (e.g. `prov-agy-login`). */
  providerId?: string;
  /** Optional active runtime type (`agy`, `claude-code`, `codex`, `grok`). */
  runtimeType?: string;
  disabled?: boolean;
  onSwitched?: (accountId: string | null, label: string) => void;
}

type QuotaHealth = "healthy" | "warning" | "critical";

function formatAccountQuotaBrief(account: ProviderPoolAccount): string {
  const valid = account.windows.filter((w) => w.utilization !== null && Number.isFinite(w.utilization));
  if (valid.length === 0) return "";
  const primary = valid.filter(
    (w) => (w.quota_group || "").toLowerCase() === "gemini" || w.window_name.toLowerCase().startsWith("agy_gemini"),
  );
  const chosen = (primary.length > 0 ? primary : valid)
    .slice()
    .sort((a, b) => (a.window_minutes ?? Number.MAX_SAFE_INTEGER) - (b.window_minutes ?? Number.MAX_SAFE_INTEGER))
    .slice(0, 2);
  const parts = chosen.map((w) => {
    const rem = Math.max(0, Math.min(100, 100 - Math.round((w.utilization ?? 0) * 100)));
    const tag =
      w.window_minutes === 300 || w.window_name.endsWith("_5h")
        ? "5h"
        : w.window_minutes === 10080 || w.window_name.endsWith("_weekly")
          ? "周"
          : "";
    return tag ? `${tag}剩 ${rem}%` : `剩 ${rem}%`;
  });
  return parts.length > 0 ? ` · ${parts.join(" / ")}` : "";
}

function accountHealth(account: ProviderPoolAccount): QuotaHealth {
  if (account.status === "signed_out") return "critical";
  if (account.status === "paused" || account.cooldowns.length > 0) return "warning";
  for (const win of account.windows) {
    if (win.status === "rejected" || (win.utilization !== null && win.utilization >= 1)) {
      return "critical";
    }
    if (win.status === "warning" || (win.utilization !== null && win.utilization >= 0.85)) {
      return "warning";
    }
  }
  return "healthy";
}

function poolSummaryHealth(accounts: ProviderPoolAccount[], active: ProviderPoolAccount | null): QuotaHealth {
  if (active) return accountHealth(active);
  const activeRows = accounts.filter((a) => a.status === "active");
  if (activeRows.length === 0) return accounts.length > 0 ? "critical" : "healthy";
  if (activeRows.some((a) => accountHealth(a) === "healthy")) return "healthy";
  if (activeRows.some((a) => accountHealth(a) === "warning")) return "warning";
  return "critical";
}

export type PoolRotationMode = "pinned" | "rotated" | "pooled" | "none";
export type PoolRotationReason = "cooldown" | "unavailable" | "recent_activity" | null;

export interface PoolRotationState {
  mode: PoolRotationMode;
  primaryAccount: ProviderPoolAccount | null;
  activeAccount: ProviderPoolAccount | null;
  poolSize: number;
  readyCount: number;
  coolingDownCount: number;
  rotatedFromLabel: string | null;
  rotatedReason: PoolRotationReason;
}

function sortPoolAccountsByPriority(accounts: ProviderPoolAccount[]): ProviderPoolAccount[] {
  return [...accounts].sort((a, b) => {
    if (a.priority !== b.priority) return a.priority - b.priority;
    return (a.label || a.account_id).localeCompare(b.label || b.account_id);
  });
}

function parseTimestampMs(raw: string | null): number {
  if (!raw) return Number.NaN;
  const ts = Date.parse(raw);
  return Number.isFinite(ts) ? ts : Number.NaN;
}

/**
 * Derive the currently active pooled account and whether the provider pool has
 * rotated away from its highest-priority primary account.
 */
export function resolvePoolRotationState(
  accounts: ProviderPoolAccount[],
  pinnedAccountId: string | null = null,
): PoolRotationState {
  if (accounts.length === 0) {
    return {
      mode: "none",
      primaryAccount: null,
      activeAccount: null,
      poolSize: 0,
      readyCount: 0,
      coolingDownCount: 0,
      rotatedFromLabel: null,
      rotatedReason: null,
    };
  }

  const sorted = sortPoolAccountsByPriority(accounts);
  const primaryAccount = sorted[0];
  const activeRows = sorted.filter((a) => a.status === "active");
  const readyRows = activeRows.filter((a) => a.cooldowns.length === 0);
  const coolingDownCount = activeRows.filter((a) => a.cooldowns.length > 0).length;

  if (pinnedAccountId) {
    const pinned = sorted.find((a) => a.account_id === pinnedAccountId) ?? null;
    if (pinned) {
      return {
        mode: "pinned",
        primaryAccount,
        activeAccount: pinned,
        poolSize: sorted.length,
        readyCount: readyRows.length,
        coolingDownCount,
        rotatedFromLabel: null,
        rotatedReason: null,
      };
    }
  }

  // Prefer the most recently used ready account, else the highest-priority ready/active account.
  let recentReady: ProviderPoolAccount | null = null;
  let recentReadyTs = Number.NEGATIVE_INFINITY;
  for (const acc of readyRows) {
    const ts = parseTimestampMs(acc.last_used_at);
    if (Number.isFinite(ts) && ts > recentReadyTs) {
      recentReadyTs = ts;
      recentReady = acc;
    }
  }
  const activeAccount = recentReady ?? readyRows[0] ?? activeRows[0] ?? primaryAccount;

  if (sorted.length >= 2 && activeAccount.account_id !== primaryAccount.account_id) {
    const rotatedReason: PoolRotationReason =
      primaryAccount.cooldowns.length > 0
        ? "cooldown"
        : primaryAccount.status !== "active"
          ? "unavailable"
          : "recent_activity";
    return {
      mode: "rotated",
      primaryAccount,
      activeAccount,
      poolSize: sorted.length,
      readyCount: readyRows.length,
      coolingDownCount,
      rotatedFromLabel: primaryAccount.label || primaryAccount.account_id,
      rotatedReason,
    };
  }

  return {
    mode: "pooled",
    primaryAccount,
    activeAccount,
    poolSize: sorted.length,
    readyCount: readyRows.length,
    coolingDownCount,
    rotatedFromLabel: null,
    rotatedReason: null,
  };
}

export function formatPoolRotationTooltip(
  rotation: PoolRotationState,
  tx: (zh: string, en: string) => string,
  runtimeLabel?: string,
): string {
  const active = rotation.activeAccount;
  if (!active) return "";
  const activeName = active.label || active.account_id;
  const emailPart = active.email_hint ? ` (${active.email_hint})` : "";
  const prefix = runtimeLabel ? `${runtimeLabel} ` : "";
  if (rotation.mode === "rotated") {
    const fromLabel = rotation.rotatedFromLabel || "";
    const reasonText =
      rotation.rotatedReason === "cooldown"
        ? tx("冷却中", "cooling down")
        : rotation.rotatedReason === "unavailable"
          ? tx("不可用", "unavailable")
          : tx("配额调度", "pool rotation");
    return tx(
      `${prefix}账号池已自动轮转：${fromLabel}（${reasonText}）→ ${activeName}${emailPart}（${rotation.readyCount}/${rotation.poolSize} 可用）`,
      `${prefix}Pool auto-rotated: ${fromLabel} (${reasonText}) -> ${activeName}${emailPart} (${rotation.readyCount}/${rotation.poolSize} ready)`,
    );
  }
  if (rotation.mode === "pinned") {
    return tx(
      `${prefix}会话已固定账号：${activeName}${emailPart}（池内共 ${rotation.poolSize} 个账号）`,
      `${prefix}Session pinned to ${activeName}${emailPart} (${rotation.poolSize} pooled accounts)`,
    );
  }
  return tx(
    `${prefix}账号池当前使用：${activeName}${emailPart}（${rotation.readyCount}/${rotation.poolSize} 可用）`,
    `${prefix}Pooled account active: ${activeName}${emailPart} (${rotation.readyCount}/${rotation.poolSize} ready)`,
  );
}

const DOT_CLASS: Record<QuotaHealth, string> = {
  healthy: "bg-emerald-500",
  warning: "bg-amber-500",
  critical: "bg-destructive",
};

const HEALTH_LABEL: Record<QuotaHealth, string> = {
  healthy: "配额健康",
  warning: "冷却或配额偏紧",
  critical: "需重新登录或配额耗尽",
};

/**
 * Compact Orca-style OAuth account switcher pill for the composer toolbar.
 *
 * Performs zero-kill, process-isolated per-session hot-switching via `provider_pool.pin_session_account`
 * and quietly hides itself when no session/OAuth pool context is active or the pool API is unavailable.
 */
export function WorkAccountSwitcher({
  sessionKey,
  providerId,
  runtimeType,
  disabled = false,
  onSwitched,
}: WorkAccountSwitcherProps) {
  const { tx } = useWorkLocale();
  const [accounts, setAccounts] = useState<ProviderPoolAccount[] | null>(null);
  const [providerModes, setProviderModes] = useState<Record<string, ProviderOAuthMode>>({});
  const [pinnedAccountId, setPinnedAccountId] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ kind: "status" | "error"; text: string } | null>(null);
  const [highlightedAccountId, setHighlightedAccountId] = useState<string | null>(null);
  const [copiedAuthUrl, setCopiedAuthUrl] = useState(false);
  const [oauthJob, setOauthJob] = useState<{
    jobId: string;
    state: PoolOAuthJobState;
    authUrl: string | null;
    accountId: string | null;
    message: string;
    error: string | null;
  } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  const normalizedSessionKey = (sessionKey || "").trim();
  const runtimeEligible = !runtimeType || POOL_RUNTIMES.has(runtimeType);

  useEffect(() => {
    if (!normalizedSessionKey || !runtimeEligible) {
      setAccounts(null);
      setPinnedAccountId(null);
      setOauthJob(null);
      setHighlightedAccountId(null);
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    Promise.allSettled([
      Promise.resolve(fetchProviderPoolAccounts(providerId || undefined, ctrl.signal)),
      Promise.resolve(getSessionPoolAccount(normalizedSessionKey, ctrl.signal)),
    ]).then(([accountsRes, pinRes]) => {
      if (!live || ctrl.signal.aborted) return;
      if (accountsRes.status === "fulfilled" && Array.isArray(accountsRes.value)) {
        setAccounts(accountsRes.value);
        setProviderModes(getCachedProviderPoolModes());
      } else {
        setAccounts(null);
        setProviderModes({});
      }
      if (pinRes.status === "fulfilled" && pinRes.value && typeof pinRes.value === "object") {
        setPinnedAccountId(pinRes.value.account_id ?? null);
      } else {
        setPinnedAccountId(null);
      }
    });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [normalizedSessionKey, providerId, runtimeType, runtimeEligible]);

  useEffect(() => {
    if (!oauthJob || oauthJob.state === "completed" || oauthJob.state === "failed") return;
    let alive = true;
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => {
      void pollPoolOAuthLogin(oauthJob.jobId, ctrl.signal)
        .then(async (res) => {
          if (!alive || ctrl.signal.aborted) return;
          setOauthJob({
            jobId: res.job_id,
            state: res.state,
            authUrl: res.auth_url,
            accountId: res.account_id,
            message: res.message,
            error: res.error,
          });
          if (res.state === "completed") {
            const refreshed = await fetchProviderPoolAccounts(providerId || undefined);
            if (!alive) return;
            setAccounts(refreshed);
            if (res.account_id) setHighlightedAccountId(res.account_id);
            setToast({
              kind: "status",
              text: res.message || "新账号已导入，点击即可一键切换",
            });
          } else if (res.state === "failed" && res.error) {
            setToast({ kind: "error", text: res.error });
          }
        })
        .catch((err: unknown) => {
          if (!alive || ctrl.signal.aborted) return;
          const msg = errorText(err);
          setOauthJob((prev) =>
            prev ? { ...prev, state: "failed", error: msg, message: "轮询登录状态失败" } : null,
          );
          setToast({ kind: "error", text: msg });
        });
    }, 1200);
    return () => {
      alive = false;
      window.clearTimeout(timer);
      ctrl.abort();
    };
  }, [oauthJob, providerId]);

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("mousedown", onPointer);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onPointer);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  if (!normalizedSessionKey || !runtimeEligible || accounts === null) return null;

  const matchingAccounts = accounts.filter((acct) => {
    if (providerId && acct.provider_id !== providerId) return false;
    if (runtimeType && acct.runtime_type !== runtimeType) return false;
    return true;
  });

  // Hide unobtrusively when there are no pooled accounts and no explicit OAuth provider context.
  if (matchingAccounts.length === 0 && !providerId) return null;

  const effectiveProviderId = providerId || matchingAccounts[0]?.provider_id || "";
  const providerUsesHost = Boolean(effectiveProviderId && providerModes[effectiveProviderId] === "host");
  const isPinnedHost = pinnedAccountId === HOST_LOGIN_ACCOUNT_ID;
  const activePinned = isPinnedHost
    ? null
    : matchingAccounts.find((acct) => acct.account_id === pinnedAccountId) ?? null;
  const effectiveHost = isPinnedHost || (!activePinned && providerUsesHost);
  const rotation = effectiveHost
    ? resolvePoolRotationState([], null)
    : resolvePoolRotationState(matchingAccounts, pinnedAccountId);
  const health: QuotaHealth = effectiveHost ? "healthy" : poolSummaryHealth(matchingAccounts, activePinned);
  const pillLabel = isPinnedHost || effectiveHost
    ? tx("本机默认登录", "Host CLI")
    : activePinned
      ? activePinned.label
      : tx("自动轮转", "Auto pool");
  const pillSubtitle = activePinned?.email_hint ? ` · ${activePinned.email_hint}` : "";
  const rotationTooltip = formatPoolRotationTooltip(rotation, tx);
  const showSubtleRotationPill = Boolean(
    !effectiveHost
    && rotation.activeAccount
    && (
      rotation.mode === "rotated"
      || (rotation.mode === "pooled" && (rotation.poolSize >= 2 || Boolean(rotation.activeAccount.last_used_at)))
      || (rotation.mode === "pinned" && rotation.poolSize >= 2)
    ),
  );

  const handleSelectAccount = async (account: ProviderPoolAccount | typeof HOST_LOGIN_ACCOUNT_ID | null) => {
    if (busy) return;
    setBusy(true);
    setToast(null);
    try {
      const nextId = account === HOST_LOGIN_ACCOUNT_ID ? HOST_LOGIN_ACCOUNT_ID : account ? account.account_id : null;
      const res = await pinSessionPoolAccount(normalizedSessionKey, nextId);
      setPinnedAccountId(res.account_id);
      setOpen(false);
      const nextLabel =
        account === HOST_LOGIN_ACCOUNT_ID
          ? tx("复用本机默认 OAuth 登录 (Host CLI)", "Reuse Host OAuth CLI")
          : account
            ? account.label
            : providerUsesHost
              ? tx("跟随供应商设置（本机默认登录）", "Follow Provider (Host CLI)")
              : tx("自动轮转 (Auto Pool)", "Auto Pool");
      setToast({
        kind: "status",
        text:
          account === HOST_LOGIN_ACCOUNT_ID
            ? tx("已切换为复用本机默认 OAuth 登录，不影响其他运行中会话", "Switched to host default OAuth CLI login without interrupting other sessions")
            : account
              ? tx(`已热切换至 ${account.label}，不影响其他运行中会话`, `Hot-switched to ${account.label} without interrupting other sessions`)
              : providerUsesHost
                ? tx("已恢复跟随供应商模式（本机默认登录），不影响其他运行中会话", "Following provider mode (Host CLI) without interrupting other sessions")
                : tx("已切换至自动轮转 (Auto Pool)，不影响其他运行中会话", "Switched to Auto Pool without interrupting other sessions"),
      });
      onSwitched?.(res.account_id, nextLabel);
    } catch (err) {
      setToast({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  const oauthInFlight =
    oauthJob !== null && oauthJob.state !== "completed" && oauthJob.state !== "failed";

  const handleStartOAuthLogin = async () => {
    if (busy || oauthInFlight || !effectiveProviderId) return;
    setBusy(true);
    setToast(null);
    try {
      const started = await startPoolOAuthLogin(effectiveProviderId, { mode: "browser" });
      setOauthJob({
        jobId: started.job_id,
        state: started.state,
        authUrl: started.auth_url,
        accountId: null,
        message: started.message,
        error: null,
      });
      if (started.state === "completed") {
        const refreshed = await fetchProviderPoolAccounts(providerId || undefined);
        setAccounts(refreshed);
        setToast({ kind: "status", text: started.message || "新账号已导入，点击即可一键切换" });
      }
    } catch (err) {
      setToast({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleCopyAuthUrl = async (url: string) => {
    try {
      await navigator.clipboard.writeText(url);
      setCopiedAuthUrl(true);
      setTimeout(() => setCopiedAuthUrl(false), 1800);
    } catch {
      setCopiedAuthUrl(false);
    }
  };

  const handleSaveHostSnapshot = async () => {
    if (busy || !effectiveProviderId) return;
    setBusy(true);
    setToast(null);
    try {
      const imported = await importHostPoolAccount(effectiveProviderId);
      const refreshed = await fetchProviderPoolAccounts(providerId || undefined);
      setAccounts(refreshed);
      setHighlightedAccountId(imported.account.account_id);
      setToast({
        kind: "status",
        text: `已导入本机登录「${imported.account.label}」（进程隔离存储）`,
      });
    } catch (err) {
      setToast({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div ref={rootRef} className="relative inline-flex flex-wrap items-center gap-1.5">
      <button
        type="button"
        disabled={disabled || busy}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label="切换当前会话 OAuth 账号"
        title={`当前账号：${pillLabel}${pillSubtitle}（${HEALTH_LABEL[health]}）`}
        onClick={() => setOpen((prev) => !prev)}
        className="inline-flex h-7 max-w-[14rem] items-center gap-1.5 rounded-full border border-border/80 bg-muted/45 px-2.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
      >
        {oauthInFlight ? (
          <Loader2 className="h-3 w-3 shrink-0 animate-spin text-primary" aria-hidden="true" />
        ) : (
          <span
            className={cn("h-2 w-2 shrink-0 rounded-full", DOT_CLASS[health])}
            aria-hidden="true"
          />
        )}
        {activePinned ? (
          <UserCircle2 className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />
        ) : (
          <KeyRound className="h-3 w-3 shrink-0 text-primary/80" aria-hidden="true" />
        )}
        <span className="truncate font-medium text-foreground/90">{pillLabel}</span>
        {activePinned?.email_hint && (
          <span className="hidden truncate text-[11px] text-muted-foreground sm:inline">
            {activePinned.email_hint}
          </span>
        )}
        <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
      </button>

      {showSubtleRotationPill && rotation.activeAccount && (
        <button
          type="button"
          disabled={disabled || busy}
          data-account-rotation-pill=""
          data-rotation-mode={rotation.mode}
          aria-label={rotationTooltip}
          title={rotationTooltip}
          onClick={() => setOpen((prev) => !prev)}
          className={cn(
            "inline-flex h-5 max-w-[9.5rem] items-center gap-1 rounded-full border px-2 text-[10px] font-medium transition-opacity duration-200 motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
            rotation.mode === "rotated"
              ? "border-warning/35 bg-warning/10 text-warning hover:bg-warning/15"
              : "border-border/60 bg-muted/35 text-muted-foreground hover:bg-accent hover:text-foreground",
          )}
        >
          <ArrowRightLeft className="h-2.5 w-2.5 shrink-0 opacity-80" aria-hidden="true" />
          <span className="truncate">
            {rotation.mode === "pinned"
              ? tx("已固定", "Pinned")
              : rotation.activeAccount.label || rotation.activeAccount.account_id}
          </span>
        </button>
      )}

      {toast && (
        <span
          role={toast.kind === "error" ? "alert" : "status"}
          className={cn(
            "text-[11px]",
            toast.kind === "error" ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {toast.text}
        </span>
      )}

      {open && (
        <div
          role="listbox"
          aria-label="选择会话 OAuth 登录账号"
          className="absolute bottom-full left-0 z-30 mb-1.5 w-72 max-w-[85vw] overflow-hidden rounded-xl border border-border bg-card p-1 shadow-xl"
        >
          <div className="px-2.5 py-1.5">
            <div className="text-[11px] font-medium text-foreground">会话登录账号（零 Kill 热切换）</div>
            <div className="text-[10px] text-muted-foreground">
              每账号独立隔离目录，切换不中断其他运行中会话
            </div>
          </div>

          <div className="max-h-56 space-y-0.5 overflow-y-auto">
            <button
              type="button"
              role="option"
              aria-selected={isPinnedHost}
              disabled={busy}
              onClick={() => void handleSelectAccount(HOST_LOGIN_ACCOUNT_ID)}
              className={cn(
                "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
                isPinnedHost ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
              )}
            >
              <span className="min-w-0 flex-1">
                <span className="block font-medium">{tx("复用本机默认 OAuth 登录 (Host CLI)", "Reuse Host OAuth CLI")}</span>
                <span className="block text-[11px] text-muted-foreground">
                  {tx("直接复用本机已登录 CLI，不走隔离账号池", "Directly reuse host CLI login without pool snapshots")}
                </span>
              </span>
              {isPinnedHost && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
            </button>

            <button
              type="button"
              role="option"
              aria-selected={pinnedAccountId === null}
              disabled={busy}
              onClick={() => void handleSelectAccount(null)}
              className={cn(
                "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
                pinnedAccountId === null ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
              )}
            >
              <span className="min-w-0 flex-1">
                <span className="block font-medium">
                  {providerUsesHost ? tx("跟随供应商设置（本机默认登录）", "Follow Provider (Host CLI)") : tx("自动轮转 (Auto Pool)", "Auto Pool")}
                </span>
                <span className="block text-[11px] text-muted-foreground">
                  {providerUsesHost
                    ? tx("当前供应商默认复用宿主机 CLI 登录", "Provider currently defaults to host CLI login")
                    : tx("按配额健康度与优先级自动选择账号", "Automatically select healthy accounts by quota and priority")}
                </span>
              </span>
              {pinnedAccountId === null && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
            </button>

            {matchingAccounts.map((acct) => {
              const isPinned = pinnedAccountId === acct.account_id;
              const isHighlighted = highlightedAccountId === acct.account_id;
              const acctHealth = accountHealth(acct);
              const statusSuffix =
                acct.status === "signed_out"
                  ? " · 需重新登录"
                  : acct.status === "paused"
                    ? " · 已暂停"
                    : acct.cooldowns.length > 0
                      ? " · 冷却中"
                      : "";
              return (
                <button
                  key={acct.account_id}
                  type="button"
                  role="option"
                  aria-selected={isPinned}
                  data-highlighted={isHighlighted ? "true" : undefined}
                  disabled={busy}
                  onClick={() => void handleSelectAccount(acct)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                    isPinned
                      ? "bg-primary/10 text-primary"
                      : isHighlighted
                        ? "bg-primary/5 ring-1 ring-primary/35 text-foreground hover:bg-accent"
                        : "text-foreground hover:bg-accent",
                  )}
                >
                  <span
                    className={cn("h-2 w-2 shrink-0 rounded-full", DOT_CLASS[acctHealth])}
                    aria-hidden="true"
                  />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-center gap-1.5 font-medium">
                      <span className="truncate">{acct.label}</span>
                      {isHighlighted && (
                        <span className="shrink-0 rounded bg-primary/15 px-1 py-0.2 text-[10px] font-medium text-primary">
                          新
                        </span>
                      )}
                    </span>
                    <span className="block truncate text-[11px] text-muted-foreground">
                      {acct.email_hint || acct.account_id}
                      {formatAccountQuotaBrief(acct)}
                      {statusSuffix}
                    </span>
                  </span>
                  {isPinned && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                </button>
              );
            })}
          </div>

          {oauthJob && (
            <div
              role="status"
              aria-label="隔离 OAuth 登录进度"
              className="mt-1 space-y-1.5 rounded-lg border border-primary/30 bg-muted/30 p-2 text-[11px]"
            >
              <div className="flex items-start justify-between gap-1.5">
                <div className="flex min-w-0 items-center gap-1.5 font-medium text-foreground">
                  {oauthInFlight && <Loader2 className="h-3 w-3 shrink-0 animate-spin text-primary" aria-hidden="true" />}
                  {oauthJob.state === "completed" && (
                    <CheckCircle2 className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
                  )}
                  {oauthJob.state === "failed" && (
                    <AlertTriangle className="h-3 w-3 shrink-0 text-destructive" aria-hidden="true" />
                  )}
                  <span className="break-words">{oauthJob.message || "正在发起隔离浏览器登录…"}</span>
                </div>
                <button
                  type="button"
                  aria-label="关闭登录状态提示"
                  onClick={() => setOauthJob(null)}
                  className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              </div>
              {oauthJob.authUrl && (
                <div className="flex items-center gap-1.5 rounded border border-border/80 bg-background/80 px-2 py-1">
                  <a
                    href={oauthJob.authUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex min-w-0 flex-1 items-center gap-1 truncate font-mono text-[10px] text-primary hover:underline"
                  >
                    <ExternalLink className="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
                    <span className="truncate">{oauthJob.authUrl}</span>
                  </a>
                  <button
                    type="button"
                    onClick={() => void handleCopyAuthUrl(oauthJob.authUrl!)}
                    className="inline-flex shrink-0 items-center gap-0.5 rounded px-1 py-0.5 text-[10px] text-muted-foreground hover:bg-accent hover:text-foreground"
                  >
                    <Copy className="h-2.5 w-2.5" aria-hidden="true" />
                    {copiedAuthUrl ? "已复制" : "复制"}
                  </button>
                </div>
              )}
              {oauthJob.error && <p className="break-words text-[10px] text-destructive">{oauthJob.error}</p>}
            </div>
          )}

          <div className="mt-1 space-y-0.5 border-t border-border/70 pt-1">
            {effectiveProviderId && (
              <>
                <button
                  type="button"
                  disabled={busy || oauthInFlight}
                  onClick={() => void handleStartOAuthLogin()}
                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs font-medium text-primary transition-colors hover:bg-accent disabled:opacity-50"
                >
                  <LogIn className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>+ 登录新账号</span>
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleSaveHostSnapshot()}
                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs text-foreground transition-colors hover:bg-accent disabled:opacity-50"
                >
                  <Camera className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />
                  <span>+ 导入本机登录</span>
                </button>
              </>
            )}
            <a
              href="#settings/providers"
              onClick={() => setOpen(false)}
              className="flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            >
              <span>前往 Settings → Providers 管理账号池</span>
              <ExternalLink className="h-3 w-3 shrink-0" aria-hidden="true" />
            </a>
          </div>
        </div>
      )}
    </div>
  );
}
