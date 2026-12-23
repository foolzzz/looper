import { useEffect, useId, useRef, useState } from "react";
import { AlertTriangle, Camera, CheckCircle2, Clock, Copy, ExternalLink, KeyRound, Link2, Loader2, LogIn, PauseCircle, Plus, RefreshCw, ShieldCheck, Trash2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  HOST_LOGIN_ACCOUNT_ID,
  bindProfilePoolAccount,
  clearPoolCooldown,
  fetchProfilePoolBindings,
  fetchProfilesList,
  fetchProviderPoolAccounts,
  getCachedProviderPoolModes,
  importCredentialPoolAccount,
  importHostPoolAccount,
  pollPoolOAuthLogin,
  pollPoolUsage,
  removePoolAccount,
  setProviderPoolMode,
  startPoolOAuthLogin,
  submitPoolOAuthCode,
  updatePoolAccount,
  type AgentProfile,
  type PoolOAuthJobState,
  type PoolOAuthMode,
  type ProviderOAuthMode,
  type ProviderPoolAccount,
  type ProviderPoolWindow,
} from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const POOL_RUNTIMES = new Set(["agy", "claude-code", "codex", "grok"]);

export function supportsLoginPool(auth: string, oauthRuntimeType?: string | null): boolean {
  return auth === "oauth" && !!oauthRuntimeType && POOL_RUNTIMES.has(oauthRuntimeType);
}

const QUOTA_DISPLAY_STORAGE_KEY = "looper.pool.quotaDisplayMode";
const STALE_QUOTA_MS = 60_000;

export type PoolQuotaDisplayMode = "remaining" | "used";

function readQuotaDisplayMode(): PoolQuotaDisplayMode {
  try {
    const raw = window.localStorage.getItem(QUOTA_DISPLAY_STORAGE_KEY);
    if (raw === "used" || raw === "remaining") return raw;
  } catch {
    // Fall back to default when storage is unavailable.
  }
  return "remaining";
}

function persistQuotaDisplayMode(mode: PoolQuotaDisplayMode): void {
  try {
    window.localStorage.setItem(QUOTA_DISPLAY_STORAGE_KEY, mode);
  } catch {
    // Ignore storage quota / privacy mode failures.
  }
}

const formatTime = (value: string | null) => (value ? new Date(value).toLocaleString() : "—");

function formatResetCountdown(resetsAt: string | null, nowMs: number): string | null {
  if (!resetsAt) return null;
  const targetMs = Date.parse(resetsAt);
  if (!Number.isFinite(targetMs)) return `resets ${formatTime(resetsAt)}`;
  const diffMs = targetMs - nowMs;
  if (diffMs <= 0) return `已到重置时间 (${formatTime(resetsAt)})`;
  const totalMinutes = Math.ceil(diffMs / 60_000);
  if (totalMinutes < 60) return `${totalMinutes}m 后重置 (${formatTime(resetsAt)})`;
  const totalHours = Math.floor(totalMinutes / 60);
  const remMinutes = totalMinutes % 60;
  if (totalHours < 24) {
    return `${totalHours}h${remMinutes > 0 ? `${remMinutes}m` : ""} 后重置 (${formatTime(resetsAt)})`;
  }
  const days = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return `${days}d${remHours > 0 ? `${remHours}h` : ""} 后重置 (${formatTime(resetsAt)})`;
}

const KNOWN_WINDOW_LABELS: Record<string, string> = {
  agy_gemini_models_5h: "Gemini Models 5h",
  agy_gemini_models_weekly: "Gemini Models Weekly",
  agy_claude_and_gpt_models_5h: "Claude and GPT Models 5h",
  agy_claude_and_gpt_models_weekly: "Claude and GPT Models Weekly",
  claude_5h: "Claude 5h",
  claude_weekly: "Claude Weekly",
  codex_5h: "Codex 5h",
  codex_weekly: "Codex Weekly",
  codex_monthly: "Codex Monthly",
  grok_5h: "Grok 5h",
  grok_weekly: "Grok Weekly",
  grok_monthly: "Grok Monthly",
};

const ACRONYM_TOKENS: Record<string, string> = {
  gpt: "GPT",
  ai: "AI",
  api: "API",
  "3p": "3P",
  "5h": "5h",
};

export function formatWindowName(window: ProviderPoolWindow): string {
  const key = window.window_name.trim().toLowerCase();
  if (KNOWN_WINDOW_LABELS[key]) return KNOWN_WINDOW_LABELS[key];
  // Strip at most ONE leading runtime prefix unless stripping leaves only the
  // window suffix (`5h` / `weekly` / `monthly`), so `codex_weekly` stays
  // `Codex Weekly` and `agy_claude_and_gpt_models_5h` keeps `Claude`.
  const candidateStripped = window.window_name.replace(/^(?:agy|claude|codex|grok)_/i, "");
  const strippedLower = candidateStripped.trim().toLowerCase();
  const stripped =
    strippedLower === "5h" || strippedLower === "weekly" || strippedLower === "monthly"
      ? window.window_name
      : candidateStripped;
  const parts = stripped.split("_").filter(Boolean);
  const tail = parts[parts.length - 1]?.toLowerCase();
  const hasWindowSuffix = tail === "5h" || tail === "weekly" || tail === "monthly";
  const bodyParts = hasWindowSuffix ? parts.slice(0, -1) : parts;
  const formatToken = (tok: string) => {
    const lower = tok.toLowerCase();
    if (ACRONYM_TOKENS[lower]) return ACRONYM_TOKENS[lower];
    if (lower === "and") return "and";
    return lower.charAt(0).toUpperCase() + lower.slice(1);
  };
  const body = bodyParts.map(formatToken).join(" ");
  if (hasWindowSuffix) {
    const suffix = tail === "5h" ? "5h" : tail === "monthly" ? "Monthly" : "Weekly";
    return body ? `${body} ${suffix}` : suffix;
  }
  return body || window.window_name;
}

export function sortPoolWindows(windows: readonly ProviderPoolWindow[]): ProviderPoolWindow[] {
  const groupRank = (win: ProviderPoolWindow): number => {
    const g = (win.quota_group || "").toLowerCase();
    const n = win.window_name.toLowerCase();
    if (g === "gemini" || n.startsWith("agy_gemini")) return 0;
    if (g === "all" || g === "") return 1;
    if (g === "3p" || n.includes("claude") || n.includes("gpt")) return 2;
    return 3;
  };
  return [...windows].sort((a, b) => {
    const ga = groupRank(a);
    const gb = groupRank(b);
    if (ga !== gb) return ga - gb;
    const ma = a.window_minutes ?? Number.MAX_SAFE_INTEGER;
    const mb = b.window_minutes ?? Number.MAX_SAFE_INTEGER;
    if (ma !== mb) return ma - mb;
    return a.window_name.localeCompare(b.window_name);
  });
}

function accountNeedsQuotaRefresh(account: ProviderPoolAccount, nowMs: number): boolean {
  if (account.status !== "active") return false;
  if (!account.last_quota_polled_at) return true;
  const polledMs = Date.parse(account.last_quota_polled_at);
  if (!Number.isFinite(polledMs) || nowMs - polledMs > STALE_QUOTA_MS) return true;
  if (account.last_used_at) {
    const usedMs = Date.parse(account.last_used_at);
    if (Number.isFinite(usedMs) && usedMs > polledMs) return true;
  }
  return account.windows.some((win) => {
    if (!win.resets_at) return false;
    const resetMs = Date.parse(win.resets_at);
    return Number.isFinite(resetMs) && resetMs <= nowMs;
  });
}

function PoolQuotaBar({
  window,
  displayMode,
}: {
  window: ProviderPoolWindow;
  displayMode: PoolQuotaDisplayMode;
}) {
  const usedPct = window.utilization === null ? null : Math.max(0, Math.min(100, Math.round(window.utilization * 100)));
  const remainingPct = usedPct === null ? null : 100 - usedPct;
  const barPct = displayMode === "remaining" ? remainingPct : usedPct;
  const barTone =
    window.status === "rejected" || (usedPct !== null && usedPct >= 100)
      ? "bg-destructive"
      : window.status === "warning" || (usedPct !== null && usedPct >= 90)
        ? "bg-warning"
        : "bg-primary";
  const label = formatWindowName(window);
  const resetText = formatResetCountdown(window.resets_at, Date.now());
  const pctSummary =
    usedPct === null || remainingPct === null
      ? "Unknown"
      : displayMode === "remaining"
        ? `剩余 ${remainingPct}% (${usedPct}% used)`
        : `${usedPct}% used (剩余 ${remainingPct}%)`;
  const trailingMeta = resetText
    ? ` · ${resetText}`
    : usedPct === 0
      ? " · 未使用"
      : "";

  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="font-medium">{label}</span>
        <span className="tabular-nums text-muted-foreground">
          {pctSummary}
          {trailingMeta}
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuenow={barPct ?? 0}
        aria-valuemin={0}
        aria-valuemax={100}
        className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
      >
        <div className={`h-full transition-all duration-200 ${barTone}`} style={{ width: `${barPct ?? 0}%` }} />
      </div>
    </div>
  );
}

function AccountStatusBadge({ account }: { account: ProviderPoolAccount }) {
  if (account.status === "signed_out") {
    return (
      <Badge variant="destructive" className="gap-1">
        <AlertTriangle className="h-3 w-3" aria-hidden="true" />
        Sign-in required
      </Badge>
    );
  }
  if (account.status === "paused") {
    return (
      <Badge variant="outline" className="gap-1">
        <PauseCircle className="h-3 w-3" aria-hidden="true" />
        Paused
      </Badge>
    );
  }
  if (account.cooldowns.length > 0) {
    return (
      <Badge variant="warning" className="gap-1">
        <Clock className="h-3 w-3" aria-hidden="true" />
        Cooling down
      </Badge>
    );
  }
  return (
    <Badge variant="outline" className="gap-1 text-foreground">
      <CheckCircle2 className="h-3 w-3 text-primary" aria-hidden="true" />
      Active
    </Badge>
  );
}

function PoolAccountRow({
  account,
  busy,
  highlighted = false,
  quotaDisplayMode,
  onPoll,
  onTogglePause,
  onSavePriority,
  onClearCooldown,
  onRemove,
}: {
  account: ProviderPoolAccount;
  busy: boolean;
  highlighted?: boolean;
  quotaDisplayMode: PoolQuotaDisplayMode;
  onPoll: () => void;
  onTogglePause: () => void;
  onSavePriority: (priority: number) => void;
  onClearCooldown: () => void;
  onRemove: () => void;
}) {
  const priorityId = useId();
  const [priorityText, setPriorityText] = useState(String(account.priority));
  useEffect(() => setPriorityText(String(account.priority)), [account.priority]);
  const parsedPriority = Number(priorityText.trim());
  const priorityChanged = Number.isInteger(parsedPriority) && parsedPriority !== account.priority;

  return (
    <li
      data-highlighted={highlighted ? "true" : undefined}
      className={cn(
        "space-y-2.5 rounded-md border p-3 transition-colors",
        highlighted
          ? "border-primary bg-primary/5 ring-2 ring-primary/25"
          : "border-border bg-background/60",
      )}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <span className="truncate text-sm font-medium">{account.label}</span>
            <AccountStatusBadge account={account} />
            {highlighted && (
              <Badge variant="default" className="text-[11px]">
                新账号
              </Badge>
            )}
            {account.auth_slot !== "default" && (
              <Badge variant="outline" className="font-mono text-[11px]">
                {account.auth_slot}
              </Badge>
            )}
          </div>
          <p className="break-words text-xs text-muted-foreground">
            {account.email_hint ? `${account.email_hint} · ` : ""}
            <span className="font-mono">{account.account_id}</span>
            {account.last_used_at ? ` · last used ${formatTime(account.last_used_at)}` : " · unused"}
          </p>
          {account.last_error && (
            <p className="break-words text-xs text-warning">{account.last_error}</p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <label htmlFor={priorityId} className="text-xs text-muted-foreground">
            Priority
          </label>
          <Input
            id={priorityId}
            inputMode="numeric"
            value={priorityText}
            onChange={(e) => setPriorityText(e.target.value)}
            className="h-8 w-16 font-mono text-xs"
            aria-label={`Priority for ${account.label}`}
          />
          {priorityChanged && (
            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => onSavePriority(parsedPriority)}>
              Save
            </Button>
          )}
          <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onPoll}>
            <RefreshCw className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
            Poll
          </Button>
          {account.status !== "signed_out" && (
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onTogglePause}>
              {account.status === "paused" ? "Resume" : "Pause"}
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={busy}
            aria-label={`Remove ${account.label}`}
            onClick={onRemove}
          >
            <Trash2 className="h-3.5 w-3.5 text-destructive" aria-hidden="true" />
          </Button>
        </div>
      </div>

      {account.cooldowns.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-warning/40 bg-warning/10 px-2.5 py-1.5 text-xs">
          <div className="space-y-0.5">
            {account.cooldowns.map((cd) => (
              <p key={cd.quota_group}>
                <span className="font-medium">{cd.quota_group}</span> cooling down until{" "}
                <span className="tabular-nums">{formatTime(cd.cooldown_until)}</span> ({cd.reason})
              </p>
            ))}
          </div>
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={onClearCooldown}>
            Clear cooldown
          </Button>
        </div>
      )}

      {account.windows.length > 0 ? (
        <div className="grid gap-2 sm:grid-cols-2">
          {sortPoolWindows(account.windows).map((win) => (
            <PoolQuotaBar key={win.window_name} window={win} displayMode={quotaDisplayMode} />
          ))}
        </div>
      ) : (
        <p className="text-xs text-muted-foreground">
          No quota windows recorded yet. Click Poll to query live remaining quota.
        </p>
      )}
    </li>
  );
}

/** Multi-account OAuth login pool manager expanded inside an OAuth Provider row. */
export function ProviderLoginPool({
  providerId,
  providerName,
  runtimeType,
}: {
  providerId: string;
  providerName: string;
  runtimeType?: string;
}) {
  const formId = useId();
  const { tx } = useWorkLocale();
  const [accounts, setAccounts] = useState<ProviderPoolAccount[] | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [label, setLabel] = useState("");
  const [priority, setPriority] = useState("100");
  const [credentialJson, setCredentialJson] = useState("");
  const [copiedCli, setCopiedCli] = useState(false);
  const [oauthJob, setOauthJob] = useState<{
    jobId: string;
    mode: PoolOAuthMode;
    state: PoolOAuthJobState;
    authUrl: string | null;
    deviceCode: string | null;
    accountId: string | null;
    message: string;
    error: string | null;
    needsCode: boolean;
  } | null>(null);
  const [authCode, setAuthCode] = useState("");
  const [submittingCode, setSubmittingCode] = useState(false);
  const [highlightedAccountId, setHighlightedAccountId] = useState<string | null>(null);
  const [copiedAuthUrl, setCopiedAuthUrl] = useState(false);
  const [copiedDeviceCode, setCopiedDeviceCode] = useState(false);
  const [profiles, setProfiles] = useState<AgentProfile[]>([]);
  const [profileBindings, setProfileBindings] = useState<Record<string, string>>({});
  const [authMode, setAuthMode] = useState<ProviderOAuthMode>("pool");
  const [quotaDisplayMode, setQuotaDisplayMode] = useState<PoolQuotaDisplayMode>(readQuotaDisplayMode);
  const autoPolledProviderRef = useRef<string | null>(null);
  const reloadRef = useRef<(signal?: AbortSignal) => Promise<void>>(async () => {});

  const handleQuotaDisplayMode = (mode: PoolQuotaDisplayMode) => {
    setQuotaDisplayMode(mode);
    persistQuotaDisplayMode(mode);
  };

  const resolvedRuntime =
    runtimeType ||
    (providerId.toLowerCase().includes("agy") || providerName.toLowerCase().includes("agy")
      ? "agy"
      : providerId.toLowerCase().includes("codex") || providerName.toLowerCase().includes("codex")
        ? "codex"
        : providerId.toLowerCase().includes("grok") || providerName.toLowerCase().includes("grok")
          ? "grok"
          : (accounts ?? [])[0]?.runtime_type || "");
  const isAgy = resolvedRuntime === "agy";
  const supportsDeviceAuth = resolvedRuntime === "codex" || resolvedRuntime === "grok";

  const cliCommand = `looper provider-pool login --provider ${providerId}`;

  const reload = async (signal?: AbortSignal) => {
    setError("");
    let rows: ProviderPoolAccount[] = [];
    try {
      rows = await fetchProviderPoolAccounts(providerId, signal);
      const modesMap = getCachedProviderPoolModes();
      if (!signal?.aborted) {
        setAccounts(rows);
        setAuthMode(modesMap[providerId] === "host" ? "host" : "pool");
      }
    } catch (err) {
      if (!signal?.aborted) setError(errorText(err));
      return;
    }
    if (rows.length === 0) {
      if (!signal?.aborted) {
        setProfiles([]);
        setProfileBindings({});
      }
      return;
    }
    const [profilesRes, bindingsRes] = await Promise.allSettled([
      fetchProfilesList(signal),
      fetchProfilePoolBindings(signal),
    ]);
    if (signal?.aborted) return;
    if (profilesRes.status === "fulfilled" && Array.isArray(profilesRes.value?.profiles)) {
      setProfiles(profilesRes.value.profiles.filter((p) => p.provider?.provider_id === providerId));
    }
    if (bindingsRes.status === "fulfilled" && bindingsRes.value && typeof bindingsRes.value === "object") {
      setProfileBindings(bindingsRes.value);
    }
    if (
      autoPolledProviderRef.current !== providerId &&
      rows.some((acct) => accountNeedsQuotaRefresh(acct, Date.now()))
    ) {
      autoPolledProviderRef.current = providerId;
      void pollPoolUsage({ provider_id: providerId })
        .then((refreshed) => {
          if (!signal?.aborted && Array.isArray(refreshed) && refreshed.length > 0) {
            setAccounts(refreshed);
          }
        })
        .catch(() => {
          // Background refresh is best-effort; cached windows remain visible.
        });
    }
  };
  reloadRef.current = reload;

  useEffect(() => {
    const controller = new AbortController();
    autoPolledProviderRef.current = null;
    setOauthJob(null);
    setAuthCode("");
    setHighlightedAccountId(null);
    void reload(controller.signal);
    return () => controller.abort();
  }, [providerId]);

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
            mode: oauthJob.mode,
            state: res.state,
            authUrl: res.auth_url,
            deviceCode: res.device_code ?? oauthJob.deviceCode,
            accountId: res.account_id,
            message: res.message,
            error: res.error,
            needsCode: Boolean(res.needs_code ?? oauthJob.needsCode),
          });
          if (res.state === "completed") {
            if (res.account_id) setHighlightedAccountId(res.account_id);
            setAuthCode("");
            setNotice(res.message || "OAuth 登录完成并已导入账号。");
            await reloadRef.current();
          } else if (res.state === "failed" && res.error) {
            setError(res.error);
          }
        })
        .catch((err: unknown) => {
          if (!alive || ctrl.signal.aborted) return;
          setOauthJob((prev) =>
            prev
              ? { ...prev, state: "failed", error: errorText(err), message: "轮询登录状态失败" }
              : null,
          );
        });
    }, 1200);
    return () => {
      alive = false;
      window.clearTimeout(timer);
      ctrl.abort();
    };
  }, [oauthJob]);

  const runAction = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await fn();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const handleStartOAuthLogin = (mode: PoolOAuthMode = "browser") =>
    void runAction(async () => {
      setAuthCode("");
      const started = await startPoolOAuthLogin(providerId, { mode });
      const needsCode = Boolean(started.needs_code ?? (isAgy && mode === "code"));
      setOauthJob({
        jobId: started.job_id,
        mode,
        state: started.state,
        authUrl: started.auth_url,
        deviceCode: started.device_code ?? null,
        accountId: null,
        message: started.message,
        error: null,
        needsCode,
      });
      if (started.state === "completed") {
        setNotice(started.message || "OAuth 登录完成并已导入账号。");
        await reload();
      }
    });

  const handleSubmitAuthCode = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!oauthJob || submittingCode) return;
    const cleaned = authCode.trim();
    if (!cleaned) {
      setError(isAgy ? "请先粘贴浏览器返回的授权码。" : "请先粘贴浏览器跳转后的回调链接或授权码。");
      return;
    }
    setSubmittingCode(true);
    setError("");
    try {
      const res = await submitPoolOAuthCode(oauthJob.jobId, cleaned);
      setAuthCode("");
      setOauthJob({
        jobId: res.job_id,
        mode: oauthJob.mode,
        state: res.state,
        authUrl: res.auth_url,
        deviceCode: res.device_code ?? oauthJob.deviceCode,
        accountId: res.account_id,
        message: res.message,
        error: res.error,
        needsCode: Boolean(res.needs_code ?? oauthJob.needsCode),
      });
      if (res.state === "completed") {
        if (res.account_id) setHighlightedAccountId(res.account_id);
        setNotice(res.message || "OAuth 登录完成并已导入账号。");
        await reload();
      } else if (res.state === "failed" && res.error) {
        setError(res.error);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSubmittingCode(false);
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

  const handleCopyDeviceCode = async (code: string) => {
    try {
      await navigator.clipboard.writeText(code);
      setCopiedDeviceCode(true);
      setTimeout(() => setCopiedDeviceCode(false), 1800);
    } catch {
      setCopiedDeviceCode(false);
    }
  };

  const handleImportHost = () =>
    void runAction(async () => {
      const res = await importHostPoolAccount(providerId);
      setHighlightedAccountId(res.account.account_id);
      setNotice(`已保存当前本机登录快照 (${res.imported_from}) 为「${res.account.label}」— 独立隔离目录存储，不干扰其他进程。`);
      await reload();
    });

  const handleSwitchAuthMode = (nextMode: ProviderOAuthMode) => {
    if (busy || nextMode === authMode) return;
    void runAction(async () => {
      const res = await setProviderPoolMode(providerId, nextMode);
      setAuthMode(res.mode);
      setNotice(
        res.mode === "host"
          ? tx(
              `已切换为「复用本机默认 OAuth 登录」：${providerName} 将直接复用宿主机已登录的 CLI 会话（下方池账号保留不变，随时可切回）。`,
              `Switched ${providerName} to host default OAuth CLI login (saved pool accounts remain intact).`,
            )
          : tx(
              `已切换为「使用隔离账号池」：${providerName} 将按账号池优先级与配额健康度运行（池为空时自动回退至本机默认登录）。`,
              `Switched ${providerName} to isolated account pool (falls back to host login when empty).`,
            ),
      );
    });
  };

  const handleBindProfile = (profile: AgentProfile, nextAccountId: string) =>
    void runAction(async () => {
      const target = nextAccountId.trim() || null;
      const res = await bindProfilePoolAccount(profile.profile_id, target);
      setProfileBindings((prev) => {
        const next = { ...prev };
        if (res.account_id) next[profile.profile_id] = res.account_id;
        else delete next[profile.profile_id];
        return next;
      });
      if (res.account_id === HOST_LOGIN_ACCOUNT_ID) {
        setNotice(
          tx(
            `已将 Profile「${profile.name}」默认绑定至「复用本机默认 OAuth 登录 (Host CLI)」（重启后持久保留）。`,
            `Bound Profile "${profile.name}" to host default OAuth CLI login (persisted across restarts).`,
          ),
        );
        return;
      }
      const boundAcct = (accounts ?? []).find((a) => a.account_id === res.account_id);
      setNotice(
        boundAcct
          ? tx(
              `已将 Profile「${profile.name}」默认绑定至「${boundAcct.label}」（重启后持久保留）。`,
              `Bound Profile "${profile.name}" to "${boundAcct.label}" (persisted across restarts).`,
            )
          : tx(
              `已清除 Profile「${profile.name}」的默认账号绑定，跟随供应商凭证模式。`,
              `Cleared default account binding for Profile "${profile.name}"; following provider mode.`,
            ),
      );
    });

  const handlePollAll = () =>
    void runAction(async () => {
      const updated = await pollPoolUsage({ provider_id: providerId });
      setAccounts(updated);
      setNotice("Quota windows refreshed.");
    });

  const handleAddCredential = (e: React.FormEvent) => {
    e.preventDefault();
    if (!label.trim() || !credentialJson.trim()) {
      setError("Provide both an account label and a credential JSON payload.");
      return;
    }
    const parsedPriority = Number(priority.trim());
    void runAction(async () => {
      const created = await importCredentialPoolAccount(
        providerId,
        label.trim(),
        credentialJson,
        Number.isInteger(parsedPriority) ? parsedPriority : 100,
      );
      setLabel("");
      setPriority("100");
      setCredentialJson("");
      setAdding(false);
      setHighlightedAccountId(created.account_id);
      setNotice(`Added pooled account "${created.label}".`);
      await reload();
    });
  };

  const handleCopyCli = async () => {
    try {
      await navigator.clipboard.writeText(cliCommand);
      setCopiedCli(true);
      setTimeout(() => setCopiedCli(false), 1800);
    } catch {
      setCopiedCli(false);
    }
  };

  return (
    <section
      aria-label={`Login pool for ${providerName}`}
      className="mt-2 space-y-3 rounded-md border border-border bg-muted/20 p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-background/80 px-3 py-2">
        <div className="min-w-0 flex-1 space-y-0.5">
          <div className="text-xs font-medium text-foreground">
            {tx("CLI OAuth 凭证模式", "CLI OAuth credential source")}
          </div>
          <p className="text-[11px] text-muted-foreground">
            {authMode === "host"
              ? tx(
                  "直接复用宿主机默认 OAuth 登录的 CLI 会话（由本机 CLI 自动续期，不读取下方池快照；已保存账号保留不变）。",
                  "Directly reuses the host machine's default OAuth CLI login (auto-refreshed by the CLI; saved pool accounts remain preserved below).",
                )
              : tx(
                  "优先使用下方独立隔离账号池并支持 429 自动轮转；账号池为空时自动回退至本机默认 OAuth 登录。",
                  "Uses the isolated account pool below with automatic 429 failover; falls back to the host login when empty.",
                )}
          </p>
        </div>
        <div
          role="group"
          aria-label={tx(`${providerName} OAuth 凭证模式`, `OAuth credential mode for ${providerName}`)}
          className="inline-flex shrink-0 items-center rounded-md border border-border bg-muted/35 p-0.5 text-xs"
        >
          <button
            type="button"
            disabled={busy}
            aria-pressed={authMode === "host"}
            onClick={() => handleSwitchAuthMode("host")}
            className={cn(
              "rounded px-2.5 py-1 transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
              authMode === "host"
                ? "bg-primary font-medium text-primary-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {tx("复用本机默认登录", "Reuse host CLI")}
          </button>
          <button
            type="button"
            disabled={busy}
            aria-pressed={authMode === "pool"}
            onClick={() => handleSwitchAuthMode("pool")}
            className={cn(
              "rounded px-2.5 py-1 transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50",
              authMode === "pool"
                ? "bg-primary font-medium text-primary-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {tx("使用登录账号池", "Account pool")}
          </button>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-sm font-medium">Login pool ({accounts ? accounts.length : "…"})</h4>
          <p className="text-xs text-muted-foreground">
            Isolated per-account credentials with automatic 429 failover. Empty pool falls back to the host login.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {isAgy ? (
            <>
              <Button
                type="button"
                size="sm"
                variant="default"
                disabled={busy || (oauthJob !== null && oauthJob.state !== "completed" && oauthJob.state !== "failed")}
                onClick={() => handleStartOAuthLogin("browser")}
                title="拉起隔离 agy login，在浏览器完成 Google OAuth 并自动导入，绝不影响当前宿主机登录"
              >
                <LogIn className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                浏览器登录新账号 (隔离，不影响当前登录)
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busy || (oauthJob !== null && oauthJob.state !== "completed" && oauthJob.state !== "failed")}
                onClick={() => handleStartOAuthLogin("code")}
                title="适用于远端无浏览器环境：生成授权链接，复制粘贴授权码即可完成隔离登录"
              >
                <KeyRound className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                授权码登录 (远端无浏览器)
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="border-primary/40"
                disabled={busy}
                onClick={handleImportHost}
                title="从本机当前 AGY 登录状态原子复制快照到独立隔离目录，无需 kill 运行中的进程"
              >
                <Camera className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                导入本机当前 AGY 登录
                <span className="sr-only">Import host login</span>
              </Button>
            </>
          ) : (
            <>
              <Button
                type="button"
                size="sm"
                variant="default"
                disabled={busy || (oauthJob !== null && oauthJob.state !== "completed" && oauthJob.state !== "failed")}
                onClick={() => handleStartOAuthLogin("browser")}
              >
                <LogIn className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                {supportsDeviceAuth ? "+ 浏览器 OAuth 登录" : "+ OAuth 登录新账号"}
              </Button>
              {supportsDeviceAuth && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busy || (oauthJob !== null && oauthJob.state !== "completed" && oauthJob.state !== "failed")}
                  onClick={() => handleStartOAuthLogin("code")}
                  title="生成设备码，在任意浏览器打开授权页输入设备码即可完成隔离登录，无需本机回调端口"
                >
                  <KeyRound className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                  设备码登录 (免回调)
                </Button>
              )}
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="border-primary/40"
                disabled={busy}
                onClick={handleImportHost}
                title="从本机 CLI 登录状态原子复制快照到独立隔离目录，无需 kill 运行中的进程"
              >
                <Camera className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                保存当前本机登录快照
                <span className="sr-only">Import host login</span>
              </Button>
            </>
          )}
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => setAdding((v) => !v)}>
            <Plus className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
            Add credential
          </Button>
          <div
            role="group"
            aria-label="Quota display mode"
            className="inline-flex items-center rounded-md border border-border bg-background/70 p-0.5 text-[11px]"
          >
            <button
              type="button"
              aria-pressed={quotaDisplayMode === "remaining"}
              onClick={() => handleQuotaDisplayMode("remaining")}
              className={cn(
                "rounded px-2 py-0.5 transition-colors",
                quotaDisplayMode === "remaining"
                  ? "bg-primary/15 font-medium text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              显示剩余
            </button>
            <button
              type="button"
              aria-pressed={quotaDisplayMode === "used"}
              onClick={() => handleQuotaDisplayMode("used")}
              className={cn(
                "rounded px-2 py-0.5 transition-colors",
                quotaDisplayMode === "used"
                  ? "bg-primary/15 font-medium text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              显示已用
            </button>
          </div>
          <Button type="button" size="sm" variant="ghost" disabled={busy || !accounts?.length} onClick={handlePollAll}>
            <RefreshCw className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
            Refresh all
          </Button>
        </div>
      </div>

      <div className="flex items-start gap-2 rounded border border-border/80 bg-background/60 px-2.5 py-2 text-xs text-muted-foreground">
        <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
        <p>
          <span className="font-medium text-foreground">进程级隔离热切换（无需 Kill 运行中进程）：</span>
          每个池账号在独立的 <code className="font-mono">0700/0600</code> Staging 目录中运行并通过 CAS 仅回写自身槽位，
          绝不覆写宿主机全局登录态，也不会互相覆盖 token 或中断并发会话。
        </p>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-background/50 px-2.5 py-1.5 text-xs">
        <span className="text-muted-foreground">
          Sign in another account in isolation:{" "}
          <code className="font-mono text-foreground">{cliCommand}</code>
        </span>
        <Button type="button" size="sm" variant="ghost" onClick={() => void handleCopyCli()}>
          <Copy className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
          {copiedCli ? "Copied" : "Copy"}
        </Button>
      </div>

      {oauthJob && (
        <div
          role="status"
          aria-label="隔离 OAuth 登录状态"
          className="space-y-2 rounded-md border border-primary/30 bg-background p-3 text-xs"
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 font-medium text-foreground">
              {(oauthJob.state === "pending" || oauthJob.state === "awaiting_auth") && (
                <Loader2 className="h-3.5 w-3.5 animate-spin text-primary" aria-hidden="true" />
              )}
              {oauthJob.state === "completed" && (
                <CheckCircle2 className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
              )}
              {oauthJob.state === "failed" && (
                <AlertTriangle className="h-3.5 w-3.5 text-destructive" aria-hidden="true" />
              )}
              <span>{oauthJob.message || "正在进行隔离 OAuth 登录…"}</span>
            </div>
            <Button
              type="button"
              size="icon"
              variant="ghost"
              aria-label="关闭 OAuth 登录面板"
              className="h-6 w-6"
              onClick={() => setOauthJob(null)}
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          </div>
          {oauthJob.authUrl && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-muted/30 px-2.5 py-1.5">
              <a
                href={oauthJob.authUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex min-w-0 flex-1 items-center gap-1 truncate font-mono text-primary underline-offset-2 hover:underline"
              >
                <ExternalLink className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span className="truncate">{oauthJob.authUrl}</span>
              </a>
              <Button type="button" size="sm" variant="ghost" onClick={() => void handleCopyAuthUrl(oauthJob.authUrl!)}>
                <Copy className="mr-1 h-3 w-3" aria-hidden="true" />
                {copiedAuthUrl ? "已复制" : "复制链接"}
              </Button>
            </div>
          )}
          {oauthJob.deviceCode && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-primary/40 bg-primary/5 px-2.5 py-1.5">
              <div className="flex items-center gap-2">
                <span className="text-muted-foreground">设备码:</span>
                <code className="rounded bg-background px-2 py-0.5 font-mono text-sm font-semibold tracking-wider text-foreground">
                  {oauthJob.deviceCode}
                </code>
              </div>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => void handleCopyDeviceCode(oauthJob.deviceCode!)}
              >
                <Copy className="mr-1 h-3 w-3" aria-hidden="true" />
                {copiedDeviceCode ? "已复制" : "复制设备码"}
              </Button>
            </div>
          )}
          {oauthJob.state !== "completed" &&
            oauthJob.state !== "failed" &&
            (oauthJob.needsCode || (supportsDeviceAuth && oauthJob.mode === "browser" && !oauthJob.deviceCode)) && (
              <form onSubmit={(e) => void handleSubmitAuthCode(e)} className="flex flex-wrap items-center gap-2 pt-1">
                <Input
                  value={authCode}
                  onChange={(e) => setAuthCode(e.target.value)}
                  placeholder={
                    isAgy
                      ? "粘贴浏览器返回的 OAuth 授权码"
                      : "粘贴浏览器跳转后的回调链接 (如 http://127.0.0.1:1455/auth/callback?code=...) 或授权码"
                  }
                  aria-label={isAgy ? "粘贴 OAuth 授权码" : "粘贴回调链接或授权码"}
                  spellCheck={false}
                  autoComplete="off"
                  disabled={submittingCode}
                  className="h-8 min-w-[14rem] flex-1 font-mono text-xs"
                />
                <Button type="submit" size="sm" disabled={submittingCode || !authCode.trim()}>
                  {submittingCode ? "提交中…" : isAgy ? "提交授权码" : "完成回调 / 提交"}
                </Button>
              </form>
            )}
          {oauthJob.error && <p className="break-words text-destructive">{oauthJob.error}</p>}
        </div>
      )}

      {notice && (
        <p role="status" className="text-xs text-foreground">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="break-words text-xs text-destructive">
          {error}
        </p>
      )}

      {adding && (
        <form onSubmit={handleAddCredential} className="space-y-2.5 rounded-md border border-border bg-background p-3">
          <div className="grid gap-2 sm:grid-cols-3">
            <div className="space-y-1 sm:col-span-2">
              <label htmlFor={`${formId}-label`} className="block text-xs font-medium">
                Label *
              </label>
              <Input
                id={`${formId}-label`}
                value={label}
                onChange={(e) => setLabel(e.target.value)}
                placeholder="Work backup account"
                autoFocus
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${formId}-priority`} className="block text-xs font-medium">
                Priority
              </label>
              <Input
                id={`${formId}-priority`}
                inputMode="numeric"
                value={priority}
                onChange={(e) => setPriority(e.target.value)}
                className="font-mono"
              />
            </div>
          </div>
          <div className="space-y-1">
            <label htmlFor={`${formId}-json`} className="block text-xs font-medium">
              Credential JSON *
            </label>
            <textarea
              id={`${formId}-json`}
              value={credentialJson}
              onChange={(e) => setCredentialJson(e.target.value)}
              rows={3}
              spellCheck={false}
              placeholder='Paste isolated OAuth token JSON (stored only on disk with mode 0600, never shown again)'
              className="w-full rounded-md border border-input bg-transparent px-3 py-2 font-mono text-xs"
            />
          </div>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" disabled={busy}>
              Save account
            </Button>
            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => setAdding(false)}>
              Cancel
            </Button>
          </div>
        </form>
      )}

      {accounts === null ? (
        <p role="status" className="text-xs text-muted-foreground">
          Loading login pool…
        </p>
      ) : accounts.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          No pooled accounts yet. Import the current host login or enroll an additional account via CLI to enable automatic 429 failover.
        </p>
      ) : (
        <ul className={cn("space-y-2 transition-opacity", authMode === "host" && "opacity-75")}>
          {accounts.map((account) => (
            <PoolAccountRow
              key={account.account_id}
              account={account}
              busy={busy}
              highlighted={highlightedAccountId === account.account_id}
              quotaDisplayMode={quotaDisplayMode}
              onPoll={() =>
                void runAction(async () => {
                  await pollPoolUsage({ account_id: account.account_id });
                  await reload();
                })
              }
              onTogglePause={() =>
                void runAction(async () => {
                  await updatePoolAccount(account.account_id, {
                    status: account.status === "paused" ? "active" : "paused",
                  });
                  await reload();
                })
              }
              onSavePriority={(nextPriority) =>
                void runAction(async () => {
                  await updatePoolAccount(account.account_id, { priority: nextPriority });
                  await reload();
                })
              }
              onClearCooldown={() =>
                void runAction(async () => {
                  await clearPoolCooldown(account.account_id);
                  await reload();
                })
              }
              onRemove={() => {
                if (!confirm(`Remove pooled account "${account.label}" and wipe its local credentials?`)) return;
                void runAction(async () => {
                  await removePoolAccount(account.account_id);
                  await reload();
                });
              }}
            />
          ))}
        </ul>
      )}

      {accounts && accounts.length > 0 && profiles.length > 0 && (
        <div
          aria-label={`Agent Profile 默认账号绑定 (${providerName})`}
          className="space-y-2 rounded-md border border-border bg-background/60 p-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-1">
            <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
              <Link2 className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
              <span>Agent Profile 默认账号绑定</span>
            </div>
            <span className="text-[11px] text-muted-foreground">
              {tx(
                "优先级：会话固定 > Profile 绑定 > 供应商模式（本机 CLI / 账号池）",
                "Precedence: Session pin > Profile binding > Provider mode (Host CLI / Pool)",
              )}
            </span>
          </div>
          <ul className="space-y-1.5">
            {profiles.map((profile) => {
              const boundId = profileBindings[profile.profile_id] ?? "";
              return (
                <li
                  key={profile.profile_id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded border border-border/70 bg-muted/20 px-2.5 py-1.5 text-xs"
                >
                  <div className="min-w-0">
                    <span className="font-medium text-foreground">{profile.name}</span>
                    {profile.model?.name && (
                      <span className="ml-1.5 font-mono text-[11px] text-muted-foreground">
                        {profile.model.name}
                      </span>
                    )}
                  </div>
                  <select
                    aria-label={`为 ${profile.name} 绑定默认账号`}
                    disabled={busy}
                    value={boundId}
                    onChange={(e) => handleBindProfile(profile, e.target.value)}
                    className="h-7 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
                  >
                    <option value="">
                      {authMode === "host"
                        ? tx("跟随供应商（本机默认登录）", "Follow provider (Host CLI)")
                        : tx("自动轮转 (Auto Pool)", "Auto Pool")}
                    </option>
                    <option value={HOST_LOGIN_ACCOUNT_ID}>
                      {tx("复用本机默认 OAuth 登录 (Host CLI)", "Reuse host default OAuth CLI")}
                    </option>
                    {accounts.map((acct) => (
                      <option key={acct.account_id} value={acct.account_id}>
                        {acct.label}
                        {acct.email_hint ? ` (${acct.email_hint})` : ""}
                      </option>
                    ))}
                  </select>
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </section>
  );
}
