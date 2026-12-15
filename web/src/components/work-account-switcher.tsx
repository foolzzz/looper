import { useEffect, useRef, useState } from "react";
import { Camera, Check, ChevronDown, ExternalLink, KeyRound, UserCircle2 } from "lucide-react";
import {
  fetchProviderPoolAccounts,
  getSessionPoolAccount,
  importHostPoolAccount,
  pinSessionPoolAccount,
  type ProviderPoolAccount,
} from "@/lib/api";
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
  const [accounts, setAccounts] = useState<ProviderPoolAccount[] | null>(null);
  const [pinnedAccountId, setPinnedAccountId] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ kind: "status" | "error"; text: string } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  const normalizedSessionKey = (sessionKey || "").trim();
  const runtimeEligible = !runtimeType || POOL_RUNTIMES.has(runtimeType);

  useEffect(() => {
    if (!normalizedSessionKey || !runtimeEligible) {
      setAccounts(null);
      setPinnedAccountId(null);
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
      } else {
        setAccounts(null);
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
  const activePinned = matchingAccounts.find((acct) => acct.account_id === pinnedAccountId) ?? null;
  const health = poolSummaryHealth(matchingAccounts, activePinned);
  const pillLabel = activePinned ? activePinned.label : "自动轮转";
  const pillSubtitle = activePinned?.email_hint ? ` · ${activePinned.email_hint}` : "";

  const handleSelectAccount = async (account: ProviderPoolAccount | null) => {
    if (busy) return;
    setBusy(true);
    setToast(null);
    try {
      const nextId = account ? account.account_id : null;
      const res = await pinSessionPoolAccount(normalizedSessionKey, nextId);
      setPinnedAccountId(res.account_id);
      setOpen(false);
      const nextLabel = account ? account.label : "自动轮转 (Auto Pool)";
      setToast({
        kind: "status",
        text: account
          ? `已热切换至 ${account.label}，不影响其他运行中会话`
          : "已切换至自动轮转 (Auto Pool)，不影响其他运行中会话",
      });
      onSwitched?.(res.account_id, nextLabel);
    } catch (err) {
      setToast({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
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
      setToast({
        kind: "status",
        text: `已保存本机登录快照「${imported.account.label}」（进程隔离存储）`,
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
        <span
          className={cn("h-2 w-2 shrink-0 rounded-full", DOT_CLASS[health])}
          aria-hidden="true"
        />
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
              aria-selected={pinnedAccountId === null}
              disabled={busy}
              onClick={() => void handleSelectAccount(null)}
              className={cn(
                "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                pinnedAccountId === null ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
              )}
            >
              <span className="min-w-0 flex-1">
                <span className="block font-medium">自动轮转 (Auto Pool)</span>
                <span className="block text-[11px] text-muted-foreground">
                  按配额健康度与优先级自动选择账号
                </span>
              </span>
              {pinnedAccountId === null && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
            </button>

            {matchingAccounts.map((acct) => {
              const isPinned = pinnedAccountId === acct.account_id;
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
                  disabled={busy}
                  onClick={() => void handleSelectAccount(acct)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                    isPinned ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                  )}
                >
                  <span
                    className={cn("h-2 w-2 shrink-0 rounded-full", DOT_CLASS[acctHealth])}
                    aria-hidden="true"
                  />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-medium">{acct.label}</span>
                    <span className="block truncate text-[11px] text-muted-foreground">
                      {acct.email_hint || acct.account_id}
                      {statusSuffix}
                    </span>
                  </span>
                  {isPinned && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                </button>
              );
            })}
          </div>

          <div className="mt-1 space-y-0.5 border-t border-border/70 pt-1">
            {effectiveProviderId && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleSaveHostSnapshot()}
                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs text-foreground transition-colors hover:bg-accent disabled:opacity-50"
              >
                <Camera className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />
                <span>保存当前本机登录快照</span>
              </button>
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
