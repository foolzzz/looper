import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Cpu, KeyRound } from "lucide-react";
import {
  HOST_LOGIN_ACCOUNT_ID,
  fetchManagerSession,
  fetchProviderPoolAccounts,
  getCachedProviderPoolModes,
  getSessionPoolAccount,
  pinSessionPoolAccount,
  setManagerSessionProfile,
  type ManagerSessionEffect,
  type ManagerSessionView,
  type ProviderOAuthMode,
  type ProviderPoolAccount,
} from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const EFFECT_LABEL: Record<ManagerSessionEffect, string> = {
  current: "当前生效",
  resumes: "续用上下文",
  new_session: "下轮开新上下文",
  starts: "下轮启动",
};

/**
 * Compact inline Model / Agent Profile selector pill placed inside the Manager composer bar.
 * Gracefully hides itself when the server has no selectable choices or session metadata is unavailable.
 */
export function ComposerProfilePill({
  managerId = "manager",
  sessionId,
  disabled = false,
}: {
  managerId?: string;
  sessionId?: string;
  disabled?: boolean;
}) {
  const { tx } = useWorkLocale();
  const [view, setView] = useState<ManagerSessionView | null>(null);
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [poolAccounts, setPoolAccounts] = useState<ProviderPoolAccount[]>([]);
  const [providerModes, setProviderModes] = useState<Record<string, ProviderOAuthMode>>({});
  const [pinnedAccountId, setPinnedAccountId] = useState<string | null>(null);
  const [accountOpen, setAccountOpen] = useState(false);
  const [pinning, setPinning] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  const effectiveSessionId = sessionId && sessionId.startsWith("op-") ? sessionId : undefined;
  const pinSessionKey = `${managerId}:${sessionId || "main"}`;

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setView(null);
    setNotice("");
    Promise.resolve(fetchManagerSession(managerId, ctrl.signal, effectiveSessionId))
      .then((res) => {
        if (live && !ctrl.signal.aborted && res && Array.isArray(res.choices)) {
          setView(res);
        }
      })
      .catch(() => {
        // Silent fallback when endpoint is unmocked or unavailable.
      });
    return () => { live = false; ctrl.abort(); };
  }, [managerId, effectiveSessionId]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    Promise.allSettled([
      Promise.resolve(fetchProviderPoolAccounts(undefined, ctrl.signal)),
      Promise.resolve(getSessionPoolAccount(pinSessionKey, ctrl.signal)),
    ]).then(([accountsRes, pinRes]) => {
      if (!live || ctrl.signal.aborted) return;
      if (accountsRes.status === "fulfilled" && Array.isArray(accountsRes.value)) {
        setPoolAccounts(accountsRes.value);
        setProviderModes(getCachedProviderPoolModes());
      } else {
        setPoolAccounts([]);
        setProviderModes({});
      }
      if (pinRes.status === "fulfilled" && pinRes.value && typeof pinRes.value === "object") {
        setPinnedAccountId(pinRes.value.account_id ?? null);
      } else {
        setPinnedAccountId(null);
      }
    });
    return () => { live = false; ctrl.abort(); };
  }, [pinSessionKey, view?.effective.profile?.profile_id]);

  useEffect(() => {
    if (!open && !accountOpen) return;
    const onPointer = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
        setAccountOpen(false);
      }
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        setAccountOpen(false);
      }
    };
    window.addEventListener("mousedown", onPointer);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onPointer);
      window.removeEventListener("keydown", onKey);
    };
  }, [open, accountOpen]);

  if (!view || view.choices.length === 0) return null;

  const currentProfile = view.effective.profile;
  const matchingAccounts = currentProfile
    ? poolAccounts.filter(
        (acct) =>
          acct.runtime_type === currentProfile.runtime
          || acct.provider_id === currentProfile.provider,
      )
    : [];
  const effectiveProviderId = matchingAccounts[0]?.provider_id ?? currentProfile?.provider ?? "";
  const providerUsesHost = Boolean(effectiveProviderId && providerModes[effectiveProviderId] === "host");
  const isPinnedHost = pinnedAccountId === HOST_LOGIN_ACCOUNT_ID;
  const activePinned = isPinnedHost
    ? null
    : matchingAccounts.find((acct) => acct.account_id === pinnedAccountId) ?? null;
  const accountPillLabel = isPinnedHost || (!activePinned && providerUsesHost)
    ? tx("本机默认登录", "Host CLI")
    : activePinned
      ? activePinned.label
      : tx("自动轮转", "Auto pool");
  const label = currentProfile
    ? `${currentProfile.name}${currentProfile.model ? ` · ${currentProfile.model}` : ""}`
    : "跟随全局设置";

  const choose = async (profileId: string | null) => {
    if (saving) return;
    setSaving(true);
    setNotice("");
    try {
      const next = await setManagerSessionProfile(profileId, managerId, effectiveSessionId);
      setView(next);
      setOpen(false);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  const chooseAccount = async (accountId: string | null) => {
    if (pinning) return;
    setPinning(true);
    setNotice("");
    try {
      const res = await pinSessionPoolAccount(pinSessionKey, accountId);
      setPinnedAccountId(res.account_id);
      setAccountOpen(false);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setPinning(false);
    }
  };

  return (
    <div ref={rootRef} className="relative inline-flex flex-wrap items-center gap-1.5">
      <button
        type="button"
        disabled={disabled || saving}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label="切换当前会话模型配置"
        onClick={() => { setAccountOpen(false); setOpen((prev) => !prev); }}
        className="inline-flex h-7 max-w-[18rem] items-center gap-1.5 rounded-full border border-border/80 bg-muted/45 px-2.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
      >
        <Cpu className="h-3 w-3 shrink-0 text-primary/80" aria-hidden="true" />
        <span className="truncate">{label}</span>
        <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
      </button>

      {matchingAccounts.length > 0 && (
        <div className="relative inline-flex">
          <button
            type="button"
            disabled={disabled || pinning}
            aria-haspopup="listbox"
            aria-expanded={accountOpen}
            aria-label="选择当前会话登录账号"
            onClick={() => { setOpen(false); setAccountOpen((prev) => !prev); }}
            className="inline-flex h-7 max-w-[12rem] items-center gap-1 rounded-full border border-border/80 bg-muted/45 px-2 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
          >
            <KeyRound className="h-3 w-3 shrink-0 text-primary/80" aria-hidden="true" />
            <span className="truncate">{accountPillLabel}</span>
            <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
          </button>

          {accountOpen && (
            <div
              role="listbox"
              aria-label="选择会话固定账号"
              className="absolute bottom-full left-0 z-30 mb-1.5 w-64 max-w-[85vw] overflow-hidden rounded-xl border border-border bg-card p-1 shadow-xl"
            >
              <div className="px-2.5 py-1.5 text-[11px] font-medium text-muted-foreground">
                {tx("会话登录账号（本机 CLI / 固定 / 自动轮转）", "Session OAuth account (Host CLI / Pinned / Auto)")}
              </div>
              <div className="max-h-56 space-y-0.5 overflow-y-auto">
                <button
                  type="button"
                  role="option"
                  aria-selected={isPinnedHost}
                  disabled={pinning}
                  onClick={() => void chooseAccount(HOST_LOGIN_ACCOUNT_ID)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
                    isPinnedHost ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                  )}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block font-medium">{tx("复用本机默认 OAuth 登录", "Reuse host OAuth CLI")}</span>
                    <span className="block text-[11px] text-muted-foreground">
                      {tx("直接复用本机已登录 CLI", "Directly reuse host CLI login")}
                    </span>
                  </span>
                  {isPinnedHost && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                </button>
                <button
                  type="button"
                  role="option"
                  aria-selected={pinnedAccountId === null}
                  disabled={pinning}
                  onClick={() => void chooseAccount(null)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
                    pinnedAccountId === null ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                  )}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block font-medium">
                      {providerUsesHost
                        ? tx("跟随供应商（本机默认）", "Follow provider (Host CLI)")
                        : tx("自动轮转", "Auto pool")}
                    </span>
                    <span className="block text-[11px] text-muted-foreground">
                      {providerUsesHost
                        ? tx("按供应商设置复用本机 CLI", "Follows provider setting for host CLI")
                        : tx("按优先级自动选择健康账号", "Automatically selects healthy accounts by priority")}
                    </span>
                  </span>
                  {pinnedAccountId === null && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                </button>
                {matchingAccounts.map((acct) => {
                  const isPinned = pinnedAccountId === acct.account_id;
                  return (
                    <button
                      key={acct.account_id}
                      type="button"
                      role="option"
                      aria-selected={isPinned}
                      disabled={pinning}
                      onClick={() => void chooseAccount(acct.account_id)}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                        isPinned ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                      )}
                    >
                      <span className="min-w-0 flex-1">
                        <span className="block truncate font-medium">{acct.label}</span>
                        <span className="block truncate text-[11px] text-muted-foreground">
                          {acct.email_hint || acct.account_id}
                          {acct.status !== "active" ? ` · ${acct.status}` : acct.cooldowns.length > 0 ? " · 冷却中" : ""}
                        </span>
                      </span>
                      {isPinned && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}

      {notice && <span role="alert" className="text-[11px] text-destructive">{notice}</span>}

      {open && (
        <div
          role="listbox"
          aria-label="选择会话模型配置"
          className="absolute bottom-full left-0 z-30 mb-1.5 w-80 max-w-[85vw] overflow-hidden rounded-xl border border-border bg-card p-1 shadow-xl"
        >
          <div className="px-2.5 py-1.5 text-[11px] font-medium text-muted-foreground">
            会话模型配置（Agent Profile）
          </div>
          <div className="max-h-64 space-y-0.5 overflow-y-auto">
            {view.follow_settings && (
              <button
                type="button"
                role="option"
                aria-selected={view.selected === null}
                disabled={saving}
                onClick={() => void choose(null)}
                className={cn(
                  "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                  view.selected === null ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                )}
              >
                <span className="min-w-0 flex-1">
                  <span className="block font-medium">跟随全局设置（{view.follow_settings.name}）</span>
                  <span className="block text-[11px] text-muted-foreground">
                    {EFFECT_LABEL[view.follow_settings.effect]}
                  </span>
                </span>
                {view.selected === null && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
              </button>
            )}
            {view.choices.map((choice) => {
              const selected = view.selected?.profile_id === choice.profile_id;
              return (
                <button
                  key={choice.profile_id}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  disabled={saving || Boolean(choice.problem)}
                  onClick={() => void choose(choice.profile_id)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors disabled:opacity-50",
                    selected ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                  )}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-medium">{choice.name}</span>
                    <span className="block truncate text-[11px] text-muted-foreground">
                      {choice.runtime} · {choice.model} · {choice.problem || EFFECT_LABEL[choice.effect]}
                    </span>
                  </span>
                  {selected && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
