import { useCallback, useEffect, useId, useState } from "react";
import { CheckCircle2, ShieldAlert, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { ConfirmDialog } from "@/components/confirm-dialog";
import type {
  DesktopPendingListResponse,
  PendingDesktopConfirmation,
  PendingDesktopGrant,
} from "@/components/desktop-approval-banner";
import { useWorkLocale } from "@/lib/i18n";
import { callV1, confirmV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { errorText } from "@/lib/use-action";

export interface DesktopServiceStatus {
  running: boolean;
  socket?: string;
  code?: string;
  holderSessionId?: string | null;
  accessibilityTrusted?: boolean;
  screenRecordingTrusted?: boolean;
  error?: string;
}

export interface DesktopServiceBridge {
  status: () => Promise<DesktopServiceStatus>;
  start: () => Promise<{ ok: boolean; running?: boolean; error?: string }>;
  stop: () => Promise<{ ok: boolean; running?: boolean; error?: string }>;
}

function getDesktopServiceBridge(): DesktopServiceBridge | null {
  const desktop = (window as unknown as { looperDesktop?: { desktopService?: DesktopServiceBridge } }).looperDesktop;
  return desktop?.desktopService ?? null;
}

export interface BrowserSettingsView {
  enabled: boolean;
  user_chrome: boolean;
  desktop: boolean;
  retention_days: number;
}

export type WritePolicy = "read_only" | "confirm_each" | "allowlist";
export type LoginState = "never" | "logged_in" | "login_required";

export interface BrowserProfileView {
  id: string;
  directory: string;
  login_state: LoginState;
  login_url: string | null;
  login_hosts: string[];
  allowed_hosts: string[];
  write_hosts: string[];
  write_policy: WritePolicy;
  external_web: boolean;
  logged_in_at: string | null;
  updated_at: string | null;
}

export interface BrowserSessionView {
  id: number;
  mode: string;
  profile_id: string | null;
  initiator: string;
  task_id: string | null;
  state: string;
  end_reason: string | null;
  actions: number;
  screenshots: number;
  snapshot_chars: number;
  started_at: string | null;
  ended_at: string | null;
}

export interface BrowserActionView {
  id: number;
  session_id: number;
  seq: number;
  tool: string;
  url: string | null;
  target?: Record<string, unknown> | null;
  purpose?: string | null;
  kind: string;
  effect: string;
  level: string;
  decision: string;
  result: string;
  screenshots: string[];
  duration_ms?: number | null;
  created_at: string | null;
}

export interface BrowserProjectView {
  project_id: string;
  name: string;
  browser?: boolean;
}

export interface PendingBrowserActionConfirmation {
  confirmation_id: string;
  session_id: number;
  action_id: number;
  tool: string;
  effect: string;
  level: string;
  tab: string;
  url: string;
  snapshot_hash: string;
  args_digest: string;
  summary: string;
}

function parseHosts(raw: string): string[] {
  return raw
    .split(/[\n,]/)
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
}

function formatHosts(hosts: string[]): string {
  return hosts.join(", ");
}

type SettingsSource = "browser" | "capability";

async function fetchBootstrapSettings(): Promise<BrowserSettingsView> {
  const result = await callV1<BrowserSettingsView>("/api/v1/system/capability_settings", {
    capability: "browser",
    action: "get",
  });
  if ("status" in result) {
    throw new Error(result.impact);
  }
  return result;
}

async function fetchBrowserSettings(): Promise<{ settings: BrowserSettingsView; source: SettingsSource }> {
  try {
    const result = await callV1<BrowserSettingsView>("/api/v1/browser/settings_get", {});
    if (!("status" in result) && typeof result.enabled === "boolean") {
      return { settings: result, source: "browser" };
    }
  } catch (err) {
    if (!(err instanceof V1Error && (err.status === 404 || err.status === 403))) {
      // Fall back to bootstrap capability_settings for older servers or disabled browser domain.
    }
  }
  const fallback = await fetchBootstrapSettings();
  return { settings: fallback, source: "capability" };
}

async function saveBootstrapSettings(
  changes: Partial<BrowserSettingsView>,
): Promise<BrowserSettingsView | V1PendingConfirmation> {
  return callV1<BrowserSettingsView>("/api/v1/system/capability_settings", {
    capability: "browser",
    action: "update",
    changes,
  });
}

async function saveBrowserSettings(
  changes: Partial<BrowserSettingsView>,
  source: SettingsSource,
): Promise<BrowserSettingsView | V1PendingConfirmation> {
  if (source === "browser") {
    try {
      return await callV1<BrowserSettingsView>("/api/v1/browser/settings_update", changes);
    } catch (err) {
      if (err instanceof V1Error && err.status === 404) {
        return saveBootstrapSettings(changes);
      }
      throw err;
    }
  }
  return saveBootstrapSettings(changes);
}

const LOGIN_BADGE_VARIANT: Record<LoginState, "outline" | "default" | "destructive"> = {
  never: "outline",
  logged_in: "default",
  login_required: "destructive",
};

/** Operator-only Mode A managed browser settings, profile allowlists, and session audit view. */
export function BrowserSettingsSection() {
  const { explicitLocale, tx } = useWorkLocale();
  // Preserve legacy English defaults when locale is unset while supporting full explicit zh/en switching.
  const txLegacyEn = useCallback(
    (zh: string, en: string) => (explicitLocale === "zh" ? zh : en),
    [explicitLocale],
  );
  const retentionId = useId();
  const allowedHostsId = useId();
  const writePolicyId = useId();
  const writeHostsId = useId();
  const loginUrlId = useId();
  const loginHostsId = useId();

  const [settings, setSettings] = useState<BrowserSettingsView | null>(null);
  const [settingsSource, setSettingsSource] = useState<SettingsSource>("capability");
  const [enabledDraft, setEnabledDraft] = useState(false);
  const [userChromeDraft, setUserChromeDraft] = useState(false);
  const [desktopDraft, setDesktopDraft] = useState(false);
  const [retentionDraft, setRetentionDraft] = useState("7");
  const [settingsBusy, setSettingsBusy] = useState(false);
  const [settingsError, setSettingsError] = useState("");
  const [settingsSaved, setSettingsSaved] = useState(false);
  const [pendingSettingsConfirm, setPendingSettingsConfirm] = useState<V1PendingConfirmation | null>(null);

  const desktopServiceBridge = getDesktopServiceBridge();
  const [daemonStatus, setDaemonStatus] = useState<DesktopServiceStatus | null>(null);
  const [daemonBusy, setDaemonBusy] = useState(false);
  const [daemonError, setDaemonError] = useState("");

  const [desktopPendingGrants, setDesktopPendingGrants] = useState<PendingDesktopGrant[]>([]);
  const [desktopPendingConfirmations, setDesktopPendingConfirmations] = useState<PendingDesktopConfirmation[]>([]);
  const [desktopDecisionBusy, setDesktopDecisionBusy] = useState<string | null>(null);
  const [desktopPendingError, setDesktopPendingError] = useState("");

  const [profile, setProfile] = useState<BrowserProfileView | null>(null);
  const [allowedHosts, setAllowedHosts] = useState("");
  const [writePolicy, setWritePolicy] = useState<WritePolicy>("read_only");
  const [writeHosts, setWriteHosts] = useState("");
  const [loginUrl, setLoginUrl] = useState("");
  const [loginHosts, setLoginHosts] = useState("");
  const [externalWeb, setExternalWeb] = useState(false);
  const [profileBusy, setProfileBusy] = useState(false);
  const [profileError, setProfileError] = useState("");
  const [profileSaved, setProfileSaved] = useState(false);
  const [localhostPresetNotice, setLocalhostPresetNotice] = useState(false);
  const [pendingProfileConfirm, setPendingProfileConfirm] = useState<V1PendingConfirmation | null>(null);

  const [projects, setProjects] = useState<BrowserProjectView[]>([]);
  const [projectsError, setProjectsError] = useState("");
  const [projectBusy, setProjectBusy] = useState(false);
  const [pendingProjectConfirm, setPendingProjectConfirm] = useState<V1PendingConfirmation | null>(null);

  const [pendingActions, setPendingActions] = useState<PendingBrowserActionConfirmation[]>([]);
  const [actionDecisionBusy, setActionDecisionBusy] = useState<string | null>(null);

  const [sessions, setSessions] = useState<BrowserSessionView[]>([]);
  const [expandedSession, setExpandedSession] = useState<number | null>(null);
  const [actionsBySession, setActionsBySession] = useState<Record<number, BrowserActionView[]>>({});
  const [auditError, setAuditError] = useState("");

  const applyProfile = useCallback((next: BrowserProfileView) => {
    setProfile(next);
    setAllowedHosts(formatHosts(next.allowed_hosts));
    setWritePolicy(next.write_policy);
    setWriteHosts(formatHosts(next.write_hosts));
    setLoginUrl(next.login_url ?? "");
    setLoginHosts(formatHosts(next.login_hosts));
    setExternalWeb(next.external_web);
  }, []);

  const loadEnabledState = useCallback(async () => {
    setProfileError("");
    setAuditError("");
    setProjectsError("");
    try {
      const prof = await callV1<BrowserProfileView>("/api/v1/browser/profile_get", {});
      if ("status" in prof) {
        setProfileError(prof.impact);
      } else {
        applyProfile(prof);
      }
    } catch (err) {
      setProfileError(errorText(err));
    }
    try {
      const list = await callV1<{ sessions: BrowserSessionView[] }>("/api/v1/browser/sessions_list", { limit: 20 });
      if (!("status" in list)) {
        setSessions(list.sessions);
      }
    } catch (err) {
      setAuditError(errorText(err));
    }
    try {
      const proj = await callV1<{ projects: BrowserProjectView[] }>("/api/v1/project_admin/list", {});
      if (!("status" in proj)) {
        setProjects(proj.projects);
      }
    } catch (err) {
      setProjectsError(errorText(err));
    }
    try {
      const conf = await callV1<{ confirmations: PendingBrowserActionConfirmation[] }>(
        "/api/v1/browser/confirmations_list",
        {},
      );
      if (!("status" in conf)) {
        setPendingActions(conf.confirmations);
      }
    } catch {
      // Optional panel: keep quiet if server does not return pending list.
    }
  }, [applyProfile]);

  const loadDesktopPending = useCallback(async () => {
    setDesktopPendingError("");
    try {
      const pending = await callV1<DesktopPendingListResponse>("/api/v1/browser/desktop_pending_list", {});
      if (!("status" in pending)) {
        setDesktopPendingGrants(Array.isArray(pending.grants) ? pending.grants : []);
        setDesktopPendingConfirmations(Array.isArray(pending.confirmations) ? pending.confirmations : []);
      }
    } catch {
      // Optional panel: keep quiet when Mode C is disabled or endpoint is unavailable.
      setDesktopPendingGrants([]);
      setDesktopPendingConfirmations([]);
    }
  }, []);

  const refreshDaemonStatus = useCallback(async () => {
    if (!desktopServiceBridge) return;
    setDaemonError("");
    try {
      const st = await desktopServiceBridge.status();
      setDaemonStatus(st);
      if (st.error) setDaemonError(st.error);
    } catch (err) {
      setDaemonError(errorText(err));
    }
  }, [desktopServiceBridge]);

  const toggleDaemon = async (action: "start" | "stop") => {
    if (!desktopServiceBridge) return;
    setDaemonBusy(true);
    setDaemonError("");
    try {
      const res = action === "start" ? await desktopServiceBridge.start() : await desktopServiceBridge.stop();
      if (!res.ok && res.error) {
        setDaemonError(res.error);
      }
      await refreshDaemonStatus();
    } catch (err) {
      setDaemonError(errorText(err));
    } finally {
      setDaemonBusy(false);
    }
  };

  const loadAll = useCallback(async () => {
    setSettingsError("");
    try {
      const { settings: current, source } = await fetchBrowserSettings();
      setSettings(current);
      setSettingsSource(source);
      setEnabledDraft(current.enabled);
      setUserChromeDraft(Boolean(current.user_chrome));
      setDesktopDraft(Boolean(current.desktop));
      setRetentionDraft(String(current.retention_days));
      if (current.enabled) {
        await loadEnabledState();
        if (current.desktop) {
          await loadDesktopPending();
        } else {
          setDesktopPendingGrants([]);
          setDesktopPendingConfirmations([]);
        }
      } else {
        setProfile(null);
        setSessions([]);
        setProjects([]);
        setPendingActions([]);
        setDesktopPendingGrants([]);
        setDesktopPendingConfirmations([]);
      }
    } catch (err) {
      setSettingsError(errorText(err));
    }
  }, [loadDesktopPending, loadEnabledState]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    void refreshDaemonStatus();
  }, [refreshDaemonStatus]);

  const saveSettings = async (confirmation?: V1PendingConfirmation) => {
    const parsedRetention = Number.parseInt(retentionDraft.trim(), 10);
    if (!confirmation && (!Number.isInteger(parsedRetention) || parsedRetention < 1 || parsedRetention > 3650)) {
      setSettingsError("Retention days must be a whole number from 1 to 3650.");
      return;
    }
    setSettingsBusy(true);
    setSettingsError("");
    setSettingsSaved(false);
    try {
      const changes: Partial<BrowserSettingsView> = {
        enabled: enabledDraft,
        retention_days: parsedRetention,
      };
      if (settings && desktopDraft !== settings.desktop) {
        changes.desktop = desktopDraft;
      }
      if (settings && userChromeDraft !== settings.user_chrome) {
        changes.user_chrome = userChromeDraft;
      }
      const result = confirmation
        ? await confirmV1<BrowserSettingsView>(confirmation.confirmation_id, confirmation.session)
        : await saveBrowserSettings(changes, settingsSource);
      if ("status" in result) {
        setPendingSettingsConfirm(result);
        return;
      }
      setSettings(result);
      setEnabledDraft(result.enabled);
      setUserChromeDraft(Boolean(result.user_chrome));
      setDesktopDraft(Boolean(result.desktop));
      setRetentionDraft(String(result.retention_days));
      setSettingsSaved(true);
      setPendingSettingsConfirm(null);
      if (result.enabled) {
        await loadEnabledState();
        if (result.desktop) {
          await loadDesktopPending();
        } else {
          setDesktopPendingGrants([]);
          setDesktopPendingConfirmations([]);
        }
      } else {
        setProfile(null);
        setSessions([]);
        setProjects([]);
        setPendingActions([]);
        setDesktopPendingGrants([]);
        setDesktopPendingConfirmations([]);
      }
    } catch (err) {
      setSettingsError(errorText(err));
      setPendingSettingsConfirm(null);
    } finally {
      setSettingsBusy(false);
    }
  };

  const decideDesktopGrant = async (item: PendingDesktopGrant, decision: "approve" | "reject") => {
    setDesktopDecisionBusy(item.grant_request_id);
    setDesktopPendingError("");
    try {
      await callV1("/api/v1/browser/desktop_grant_decide", {
        grant_request_id: item.grant_request_id,
        decision,
      });
      setDesktopPendingGrants((prev) => prev.filter((row) => row.grant_request_id !== item.grant_request_id));
      await loadDesktopPending();
    } catch (err) {
      setDesktopPendingError(errorText(err));
    } finally {
      setDesktopDecisionBusy(null);
    }
  };

  const decideDesktopConfirmation = async (item: PendingDesktopConfirmation, decision: "approve" | "reject") => {
    setDesktopDecisionBusy(item.confirmation_id);
    setDesktopPendingError("");
    try {
      await callV1("/api/v1/browser/desktop_confirm", {
        confirmation_id: item.confirmation_id,
        decision,
        expected_binding_hash: item.binding_hash,
      });
      setDesktopPendingConfirmations((prev) => prev.filter((row) => row.confirmation_id !== item.confirmation_id));
      await loadDesktopPending();
    } catch (err) {
      setDesktopPendingError(errorText(err));
    } finally {
      setDesktopDecisionBusy(null);
    }
  };

  const toggleProjectBrowser = async (projectId: string, nextEnabled: boolean, confirmation?: V1PendingConfirmation) => {
    setProjectBusy(true);
    setProjectsError("");
    try {
      const result = confirmation
        ? await confirmV1<{ project_id: string; browser: boolean }>(confirmation.confirmation_id, confirmation.session)
        : await callV1<{ project_id: string; browser: boolean }>("/api/v1/browser/project_update", {
            project_id: projectId,
            browser: nextEnabled,
          });
      if ("status" in result) {
        setPendingProjectConfirm(result);
        return;
      }
      setProjects((prev) =>
        prev.map((item) => (item.project_id === result.project_id ? { ...item, browser: result.browser } : item)),
      );
      setPendingProjectConfirm(null);
    } catch (err) {
      setProjectsError(errorText(err));
      setPendingProjectConfirm(null);
    } finally {
      setProjectBusy(false);
    }
  };

  const decidePendingAction = async (
    item: PendingBrowserActionConfirmation,
    decision: "approve" | "decline",
  ) => {
    setActionDecisionBusy(item.confirmation_id);
    setAuditError("");
    try {
      await callV1("/api/v1/browser/confirm", {
        confirmation_id: item.confirmation_id,
        decision,
        expected_args_digest: item.args_digest,
      });
      setPendingActions((prev) => prev.filter((row) => row.confirmation_id !== item.confirmation_id));
      await loadEnabledState();
    } catch (err) {
      setAuditError(errorText(err));
    } finally {
      setActionDecisionBusy(null);
    }
  };

  const saveProfile = async (confirmation?: V1PendingConfirmation) => {
    setProfileBusy(true);
    setProfileError("");
    setProfileSaved(false);
    try {
      const result = confirmation
        ? await confirmV1<BrowserProfileView>(confirmation.confirmation_id, confirmation.session)
        : await callV1<BrowserProfileView>("/api/v1/browser/profile_update", {
            allowed_hosts: parseHosts(allowedHosts),
            write_policy: writePolicy,
            write_hosts: parseHosts(writeHosts),
            login_url: loginUrl.trim() || null,
            login_hosts: parseHosts(loginHosts),
            external_web: externalWeb,
          });
      if ("status" in result) {
        setPendingProfileConfirm(result);
      } else {
        applyProfile(result);
        setPendingProfileConfirm(null);
        setProfileSaved(true);
      }
    } catch (err) {
      setProfileError(errorText(err));
      setPendingProfileConfirm(null);
    } finally {
      setProfileBusy(false);
    }
  };

  const markLoginComplete = async () => {
    setProfileBusy(true);
    setProfileError("");
    try {
      const result = await callV1<BrowserProfileView>("/api/v1/browser/login_complete", {});
      if (!("status" in result)) {
        applyProfile(result);
      }
    } catch (err) {
      setProfileError(errorText(err));
    } finally {
      setProfileBusy(false);
    }
  };

  const toggleSessionActions = async (sessionId: number) => {
    if (expandedSession === sessionId) {
      setExpandedSession(null);
      return;
    }
    setExpandedSession(sessionId);
    if (actionsBySession[sessionId]) return;
    try {
      const result = await callV1<{ actions: BrowserActionView[] }>("/api/v1/browser/actions_list", {
        session_id: sessionId,
        limit: 50,
      });
      if (!("status" in result)) {
        setActionsBySession((prev) => ({ ...prev, [sessionId]: result.actions }));
      }
    } catch (err) {
      setAuditError(errorText(err));
    }
  };

  const applyLocalhostSmokePreset = () => {
    setAllowedHosts("localhost, 127.0.0.1");
    setWritePolicy("confirm_each");
    setProfileSaved(false);
    setLocalhostPresetNotice(true);
  };

  const settingsDirty =
    settings !== null &&
    (enabledDraft !== settings.enabled ||
      userChromeDraft !== Boolean(settings.user_chrome) ||
      desktopDraft !== Boolean(settings.desktop) ||
      retentionDraft.trim() !== String(settings.retention_days));

  return (
    <div className="min-w-0 space-y-6">
      <Card className="min-w-0">
        <CardHeader>
          <CardTitle>{tx("受控浏览器与桌面操控 (Mode A / B / C)", "Managed Browser & Desktop Control (Mode A / B / C)")}</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <p className="text-sm text-muted-foreground">
            {tx(
              "在服务端运行目录下启动隔离的 Chromium 托管配置（Mode A），支持域名白名单、密码脱敏与 fail-closed 动作审计；并可按需开启本机 Chrome 复用（Mode B）与 macOS 原生桌面操控（Mode C）。默认关闭，关闭时不暴露任何浏览器/桌面接口。",
              "Runs an isolated Chromium profile under the server runtime root with pipe transport, password masking, domain allowlists, and fail-closed action auditing (Mode A), with optional local Chrome attach (Mode B) and macOS desktop control (Mode C). Off by default.",
            )}
          </p>
          {settings ? (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div className="flex items-center gap-3">
                  <Switch
                    label={txLegacyEn("启用托管浏览器", "Enable managed browser")}
                    checked={enabledDraft}
                    disabled={settingsBusy || pendingSettingsConfirm !== null}
                    onChange={(checked) => {
                      setEnabledDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <div>
                    <span className="text-sm font-medium">{tx("启用托管浏览器", "Enable managed browser")}</span>
                    <span className="ml-2 text-xs text-muted-foreground">
                      {tx("Mode A · 独立隔离 Chromium", "Mode A · Isolated Chromium")}
                    </span>
                  </div>
                </div>
                <Badge variant={settings.enabled ? "default" : "outline"}>
                  {txLegacyEn(
                    `已保存：${settings.enabled ? "已开启" : "未开启"}`,
                    `Saved: ${settings.enabled ? "Enabled" : "Disabled"}`,
                  )}
                </Badge>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-4 border-t border-border/60 pt-3">
                <div className="flex items-center gap-3">
                  <Switch
                    label={tx("接管本地 Chrome", "Attach Local Chrome")}
                    checked={userChromeDraft}
                    disabled={settingsBusy || pendingSettingsConfirm !== null}
                    onChange={(checked) => {
                      setUserChromeDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <div>
                    <span className="text-sm font-medium">{tx("接管本地 Chrome", "Attach Local Chrome")}</span>
                    <span className="ml-2 text-xs text-muted-foreground">
                      {tx("Mode B · 复用当前登录态", "Mode B · Reuse local Chrome session")}
                    </span>
                  </div>
                </div>
                <Badge variant={settings.user_chrome ? "default" : "outline"}>
                  {settings.user_chrome ? tx("已开启", "Enabled") : tx("未开启", "Disabled")}
                </Badge>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-4 border-t border-border/60 pt-3">
                <div className="flex items-center gap-3">
                  <Switch
                    label={tx("macOS 原生桌面控制 Computer Use", "macOS Native Desktop Control (Computer Use)")}
                    checked={desktopDraft}
                    disabled={settingsBusy || pendingSettingsConfirm !== null}
                    onChange={(checked) => {
                      setDesktopDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <div>
                    <span className="text-sm font-medium">
                      {tx("macOS 原生桌面控制 Computer Use", "macOS Native Desktop Control (Computer Use)")}
                    </span>
                    <span className="ml-2 text-xs text-muted-foreground">
                      {tx("Mode C · 需同时开启 Mode A", "Mode C · Requires Mode A enabled")}
                    </span>
                  </div>
                </div>
                <Badge variant={settings.desktop ? "default" : "outline"}>
                  {settings.desktop ? tx("已开启", "Enabled") : tx("未开启", "Disabled")}
                </Badge>
              </div>
              {desktopServiceBridge && (
                <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border bg-muted/30 p-3">
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2 text-sm font-medium">
                      <span>{tx("本地桌面控制守护进程 (looper desktop-service)", "Local Desktop Service Daemon (looper desktop-service)")}</span>
                      <Badge variant={daemonStatus?.running ? "default" : "outline"}>
                        {daemonStatus?.running ? tx("运行中", "Running") : tx("未启动", "Stopped")}
                      </Badge>
                    </div>
                    {daemonError && (
                      <p role="alert" className="text-xs text-destructive">
                        {daemonError}
                      </p>
                    )}
                  </div>
                  <div className="flex items-center gap-2">
                    {daemonStatus?.running ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={daemonBusy}
                        onClick={() => void toggleDaemon("stop")}
                      >
                        {tx("停止桌面服务", "Stop Desktop Service")}
                      </Button>
                    ) : (
                      <Button
                        type="button"
                        size="sm"
                        disabled={daemonBusy}
                        onClick={() => void toggleDaemon("start")}
                      >
                        {tx("启动桌面服务", "Start Desktop Service")}
                      </Button>
                    )}
                  </div>
                </div>
              )}
              <div
                data-mode-c-readiness-checklist=""
                className="space-y-2 rounded-md border border-border/80 bg-muted/20 p-3 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold">
                    {tx("macOS Mode C 就绪检查清单", "macOS Mode C Readiness Checklist")}
                  </span>
                  <span className="text-muted-foreground">
                    {tx(
                      "系统设置 → 隐私与安全性 → 辅助功能 / 屏幕录制",
                      "System Settings → Privacy & Security → Accessibility / Screen Recording",
                    )}
                  </span>
                </div>
                <div className="grid gap-2 sm:grid-cols-3">
                  <div className="flex items-center justify-between gap-2 rounded border border-border/70 bg-background/80 px-2.5 py-1.5">
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      {daemonStatus?.running ? (
                        <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                      ) : (
                        <ShieldAlert className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" aria-hidden="true" />
                      )}
                      <span>desktopService</span>
                    </span>
                    <Badge variant={daemonStatus?.running ? "default" : "outline"}>
                      {desktopServiceBridge
                        ? daemonStatus?.running
                          ? tx("运行中", "Running")
                          : tx("未启动", "Stopped")
                        : tx("需桌面端", "Desktop App")}
                    </Badge>
                  </div>
                  <div className="flex items-center justify-between gap-2 rounded border border-border/70 bg-background/80 px-2.5 py-1.5">
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      {daemonStatus?.accessibilityTrusted ? (
                        <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                      ) : (
                        <ShieldAlert className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" aria-hidden="true" />
                      )}
                      <span>{tx("辅助功能 Accessibility", "Accessibility")}</span>
                    </span>
                    <Badge variant={daemonStatus?.accessibilityTrusted ? "default" : "outline"}>
                      {daemonStatus?.accessibilityTrusted === true
                        ? tx("已授权", "Trusted")
                        : daemonStatus?.accessibilityTrusted === false
                          ? tx("待授权", "Action Needed")
                          : tx("待检测", "Pending")}
                    </Badge>
                  </div>
                  <div className="flex items-center justify-between gap-2 rounded border border-border/70 bg-background/80 px-2.5 py-1.5">
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      {daemonStatus?.screenRecordingTrusted ? (
                        <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                      ) : (
                        <ShieldAlert className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" aria-hidden="true" />
                      )}
                      <span>{tx("屏幕录制 Screen Recording", "Screen Recording")}</span>
                    </span>
                    <Badge variant={daemonStatus?.screenRecordingTrusted ? "default" : "outline"}>
                      {daemonStatus?.screenRecordingTrusted === true
                        ? tx("已授权", "Trusted")
                        : daemonStatus?.screenRecordingTrusted === false
                          ? tx("待授权", "Action Needed")
                          : tx("待检测", "Pending")}
                    </Badge>
                  </div>
                </div>
              </div>
              <div className="max-w-xs space-y-1.5">
                <label htmlFor={retentionId} className="text-sm font-medium">
                  {tx("审计截图保留天数", "Audit screenshot retention (days)")}
                </label>
                <Input
                  id={retentionId}
                  type="number"
                  min={1}
                  max={3650}
                  value={retentionDraft}
                  disabled={settingsBusy || pendingSettingsConfirm !== null}
                  onChange={(event) => {
                    setRetentionDraft(event.target.value);
                    setSettingsSaved(false);
                  }}
                />
                <p className="text-xs text-muted-foreground">
                  {tx("默认保留 7 天，审计存储总上限为 2 GiB。", "Default 7 days; total audit storage is capped at 2 GiB.")}
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-3">
                <Button
                  type="button"
                  disabled={settingsBusy || !settingsDirty || pendingSettingsConfirm !== null}
                  onClick={() => void saveSettings()}
                >
                  {txLegacyEn("保存浏览器设置", "Save browser settings")}
                </Button>
                {settingsSaved && (
                  <p role="status" className="text-sm text-muted-foreground">
                    {tx("已保存", "Saved")}
                  </p>
                )}
              </div>
            </div>
          ) : (
            !settingsError && (
              <p role="status" className="text-sm text-muted-foreground">
                {tx("正在加载浏览器设置…", "Loading browser settings…")}
              </p>
            )
          )}
          {settingsError && (
            <div className="space-y-2">
              <p role="alert" className="break-words text-sm text-destructive">
                {settingsError}
              </p>
              {!settings && (
                <Button type="button" variant="outline" onClick={() => void loadAll()}>
                  {tx("重试", "Retry")}
                </Button>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      {pendingSettingsConfirm && (
        <ConfirmDialog
          title={tx("确认修改浏览器设置", "Confirm browser settings")}
          onClose={() => {
            if (!settingsBusy) setPendingSettingsConfirm(null);
          }}
        >
          <p className="whitespace-pre-wrap break-words text-sm">{pendingSettingsConfirm.impact}</p>
          <div className="flex gap-2">
            <Button
              type="button"
              disabled={settingsBusy}
              onClick={() => void saveSettings(pendingSettingsConfirm)}
            >
              {settingsBusy ? tx("保存中…", "Saving…") : txLegacyEn("确认", "Confirm")}
            </Button>
            <Button
              type="button"
              variant="outline"
              disabled={settingsBusy}
              onClick={() => setPendingSettingsConfirm(null)}
            >
              {tx("取消", "Cancel")}
            </Button>
          </div>
        </ConfirmDialog>
      )}

      {settings?.enabled && (
        <>
          <Card className="min-w-0">
            <CardHeader>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle>{txLegacyEn("托管浏览器策略 (profile-a)", "Profile Policy (profile-a)")}</CardTitle>
                <div className="flex flex-wrap items-center gap-2">
                  {profile && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={profileBusy}
                      data-localhost-smoke-preset=""
                      onClick={applyLocalhostSmokePreset}
                      className="gap-1.5 text-xs"
                    >
                      <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>{tx("一键配置 Localhost 视觉验收白名单", "1-Click Localhost Visual Smoke Preset")}</span>
                    </Button>
                  )}
                  {profile && (
                    <Badge variant={LOGIN_BADGE_VARIANT[profile.login_state]}>
                      {txLegacyEn(`登录状态：${profile.login_state}`, `Login: ${profile.login_state}`)}
                    </Badge>
                  )}
                </div>
              </div>
            </CardHeader>
            <CardContent className="space-y-4">
              {profile ? (
                <div className="space-y-4">
                  {localhostPresetNotice && (
                    <p role="status" className="rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-xs text-foreground">
                      {tx(
                        "已填入 allowed_hosts = localhost, 127.0.0.1 且 write_policy = confirm_each，点击下方保存并确认即可生效。",
                        "Filled allowed_hosts = localhost, 127.0.0.1 and write_policy = confirm_each. Click Save below to confirm.",
                      )}
                    </p>
                  )}
                  <div className="grid gap-4 md:grid-cols-2">
                    <div className="space-y-1.5">
                      <label htmlFor={allowedHostsId} className="text-sm font-medium">
                        {tx("允许访问的主机白名单（逗号分隔）", "Allowed hosts (comma-separated)")}
                      </label>
                      <Input
                        id={allowedHostsId}
                        value={allowedHosts}
                        placeholder="localhost, 127.0.0.1, app.example.test"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setAllowedHosts(event.target.value);
                          setProfileSaved(false);
                          setLocalhostPresetNotice(false);
                        }}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={writePolicyId} className="text-sm font-medium">
                        {tx("写入审批策略", "Write policy")}
                      </label>
                      <select
                        id={writePolicyId}
                        value={writePolicy}
                        disabled={profileBusy}
                        onChange={(event) => {
                          setWritePolicy(event.target.value as WritePolicy);
                          setProfileSaved(false);
                          setLocalhostPresetNotice(false);
                        }}
                        className="block h-9 w-full rounded-md border border-input bg-background px-3 py-1 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:min-h-11 pointer-coarse:text-base"
                      >
                        <option value="read_only">{tx("read_only（仅只读，默认）", "read_only (default)")}</option>
                        <option value="confirm_each">{tx("confirm_each（每次写入人工确认）", "confirm_each")}</option>
                        <option value="allowlist">
                          {tx("allowlist（白名单内可写，提交仍确认）", "allowlist (submit/activate still confirm)")}
                        </option>
                      </select>
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={writeHostsId} className="text-sm font-medium">
                        {tx("允许写入的主机（用于 allowlist 策略）", "Write hosts (for allowlist policy)")}
                      </label>
                      <Input
                        id={writeHostsId}
                        value={writeHosts}
                        placeholder="app.example.test"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setWriteHosts(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={loginUrlId} className="text-sm font-medium">
                        {tx("登录入口 URL", "Login URL")}
                      </label>
                      <Input
                        id={loginUrlId}
                        value={loginUrl}
                        placeholder="https://sso.example.test/login"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setLoginUrl(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={loginHostsId} className="text-sm font-medium">
                        {tx("登录域（命中时触发 login_expired）", "Login hosts (triggers login_expired)")}
                      </label>
                      <Input
                        id={loginHostsId}
                        value={loginHosts}
                        placeholder="sso.example.test"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setLoginHosts(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="flex min-h-11 items-center gap-3 pt-5">
                      <Switch
                        label={tx("允许只读访问外部 HTTPS 站点", "Allow external HTTPS reads")}
                        checked={externalWeb}
                        disabled={profileBusy}
                        onChange={(checked) => {
                          setExternalWeb(checked);
                          setProfileSaved(false);
                        }}
                      />
                      <span className="text-sm">{tx("允许只读访问外部 HTTPS 站点", "Allow external HTTPS reads")}</span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-3">
                    <Button type="button" disabled={profileBusy} onClick={() => void saveProfile()}>
                      {txLegacyEn("保存策略配置", "Save profile policy")}
                    </Button>
                    <Button type="button" variant="outline" disabled={profileBusy} onClick={() => void markLoginComplete()}>
                      {txLegacyEn("标记已完成登录", "Mark login complete")}
                    </Button>
                    {profileSaved && (
                      <p role="status" className="text-sm text-muted-foreground">
                        {txLegacyEn("策略已保存", "Profile saved")}
                      </p>
                    )}
                  </div>
                </div>
              ) : (
                !profileError && (
                  <p role="status" className="text-sm text-muted-foreground">
                    {tx("正在加载策略配置…", "Loading profile…")}
                  </p>
                )
              )}
              {profileError && (
                <p role="alert" className="break-words text-sm text-destructive">
                  {profileError}
                </p>
              )}
            </CardContent>
          </Card>

          {pendingProfileConfirm && (
            <ConfirmDialog
              title={tx("确认修改浏览器策略", "Confirm profile policy change")}
              onClose={() => {
                if (!profileBusy) setPendingProfileConfirm(null);
              }}
            >
              <p className="whitespace-pre-wrap break-words text-sm">{pendingProfileConfirm.impact}</p>
              <div className="flex gap-2">
                <Button type="button" disabled={profileBusy} onClick={() => void saveProfile(pendingProfileConfirm)}>
                  {profileBusy ? tx("保存中…", "Saving…") : txLegacyEn("确认", "Confirm")}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  disabled={profileBusy}
                  onClick={() => setPendingProfileConfirm(null)}
                >
                  {tx("取消", "Cancel")}
                </Button>
              </div>
            </ConfirmDialog>
          )}

          <Card className="min-w-0">
            <CardHeader>
              <CardTitle>{txLegacyEn("项目浏览器权限", "Project Browser Access")}</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <p className="text-xs text-muted-foreground">
                {tx(
                  "仅当任务由操作者发起且对应项目开启浏览器权限时，任务才会继承受控浏览器能力。",
                  "Tasks inherit browser access only when initiated by the operator and enabled on their project.",
                )}
              </p>
              {projectsError && (
                <p role="alert" className="break-words text-sm text-destructive">
                  {projectsError}
                </p>
              )}
              {projects.length === 0 ? (
                <p className="text-sm text-muted-foreground">{tx("暂无项目。", "No projects found.")}</p>
              ) : (
                <ul className="space-y-2">
                  {projects.map((proj) => {
                    const enabled = Boolean(proj.browser);
                    return (
                      <li
                        key={proj.project_id}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-3 text-sm"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-medium">{proj.name}</div>
                          <div className="font-mono text-xs text-muted-foreground">{proj.project_id}</div>
                        </div>
                        <div className="flex items-center gap-2">
                          <Switch
                            label={txLegacyEn(`为 ${proj.name} 启用浏览器`, `Enable browser for ${proj.name}`)}
                            checked={enabled}
                            disabled={projectBusy || pendingProjectConfirm !== null}
                            onChange={(checked) => void toggleProjectBrowser(proj.project_id, checked)}
                          />
                          <Badge variant={enabled ? "default" : "outline"}>
                            {enabled ? tx("开启", "On") : tx("关闭", "Off")}
                          </Badge>
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </CardContent>
          </Card>

          {pendingProjectConfirm && (
            <ConfirmDialog
              title={tx("确认修改项目浏览器权限", "Confirm project browser access")}
              onClose={() => {
                if (!projectBusy) setPendingProjectConfirm(null);
              }}
            >
              <p className="whitespace-pre-wrap break-words text-sm">{pendingProjectConfirm.impact}</p>
              <div className="flex gap-2">
                <Button
                  type="button"
                  disabled={projectBusy}
                  onClick={() => void toggleProjectBrowser("", false, pendingProjectConfirm)}
                >
                  {projectBusy ? tx("保存中…", "Saving…") : txLegacyEn("确认", "Confirm")}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  disabled={projectBusy}
                  onClick={() => setPendingProjectConfirm(null)}
                >
                  {tx("取消", "Cancel")}
                </Button>
              </div>
            </ConfirmDialog>
          )}

          {settings.desktop && (desktopPendingGrants.length > 0 || desktopPendingConfirmations.length > 0) && (
            <Card className="min-w-0">
              <CardHeader>
                <CardTitle>{tx("待审批桌面控制请求 (Mode C)", "Pending Desktop Control Requests (Mode C)")}</CardTitle>
              </CardHeader>
              <CardContent className="space-y-2">
                {desktopPendingError && (
                  <p role="alert" className="break-words text-sm text-destructive">
                    {desktopPendingError}
                  </p>
                )}
                {desktopPendingGrants.map((item) => (
                  <div key={item.grant_request_id} className="space-y-2 rounded-md border border-border p-3 text-sm">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline">{tx("应用授权", "App Grant")}</Badge>
                      <span className="font-mono text-xs">{item.bundle_id}</span>
                      <Badge variant="outline">{item.scope}</Badge>
                    </div>
                    <div className="flex gap-2">
                      <Button
                        type="button"
                        size="sm"
                        disabled={desktopDecisionBusy !== null}
                        onClick={() => void decideDesktopGrant(item, "approve")}
                      >
                        {tx("批准", "Approve")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={desktopDecisionBusy !== null}
                        onClick={() => void decideDesktopGrant(item, "reject")}
                      >
                        {tx("拒绝", "Reject")}
                      </Button>
                    </div>
                  </div>
                ))}
                {desktopPendingConfirmations.map((item) => (
                  <div key={item.confirmation_id} className="space-y-2 rounded-md border border-border p-3 text-sm">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline">{tx("操作确认", "Action Confirm")}</Badge>
                      <span className="font-mono text-xs">{item.bundle_id}</span>
                      <Badge variant="outline">{item.effect}</Badge>
                      {item.role && <span className="font-mono text-xs text-muted-foreground">{item.role}</span>}
                      {item.ref && <span className="font-mono text-xs text-muted-foreground">[{item.ref}]</span>}
                      {item.is_secure && <Badge variant="destructive">{tx("敏感输入", "Sensitive input")}</Badge>}
                      {item.requires_foreground && <Badge variant="outline">{tx("需切前台", "Foreground required")}</Badge>}
                    </div>
                    {item.model_stated_purpose && (
                      <p className="break-words text-xs text-muted-foreground">{item.model_stated_purpose}</p>
                    )}
                    <div className="flex gap-2">
                      <Button
                        type="button"
                        size="sm"
                        disabled={desktopDecisionBusy !== null}
                        onClick={() => void decideDesktopConfirmation(item, "approve")}
                      >
                        {tx("批准", "Approve")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={desktopDecisionBusy !== null}
                        onClick={() => void decideDesktopConfirmation(item, "reject")}
                      >
                        {tx("拒绝", "Reject")}
                      </Button>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}

          {pendingActions.length > 0 && (
            <Card className="min-w-0">
              <CardHeader>
                <CardTitle>{tx("待审批浏览器写入操作", "Pending Browser Write Confirmations")}</CardTitle>
              </CardHeader>
              <CardContent className="space-y-2">
                {pendingActions.map((item) => (
                  <div key={item.confirmation_id} className="space-y-2 rounded-md border border-border p-3 text-sm">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline">{item.tool}</Badge>
                      <Badge variant="outline">{item.effect}</Badge>
                      <span className="font-mono text-xs text-muted-foreground">{item.confirmation_id}</span>
                    </div>
                    <p className="break-words text-xs text-muted-foreground">{item.summary}</p>
                    <div className="flex gap-2">
                      <Button
                        type="button"
                        size="sm"
                        disabled={actionDecisionBusy !== null}
                        onClick={() => void decidePendingAction(item, "approve")}
                      >
                        {tx("批准", "Approve")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={actionDecisionBusy !== null}
                        onClick={() => void decidePendingAction(item, "decline")}
                      >
                        {tx("拒绝", "Decline")}
                      </Button>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}

          <Card className="min-w-0">
            <CardHeader>
              <CardTitle>{tx("最近浏览器操控会话", "Recent Browser Sessions")}</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              {auditError && (
                <p role="alert" className="break-words text-sm text-destructive">
                  {auditError}
                </p>
              )}
              {sessions.length === 0 ? (
                <p className="text-sm text-muted-foreground">
                  {tx("暂无浏览器会话记录。", "No browser sessions recorded yet.")}
                </p>
              ) : (
                <ul className="space-y-2">
                  {sessions.map((session) => {
                    const isOpen = expandedSession === session.id;
                    const actions = actionsBySession[session.id] ?? [];
                    return (
                      <li key={session.id} className="rounded-md border border-border p-3 text-sm">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-mono text-xs">#{session.id}</span>
                            <Badge variant="outline">{session.initiator}</Badge>
                            <Badge variant={session.state === "open" ? "default" : "outline"}>{session.state}</Badge>
                            <span className="text-xs text-muted-foreground">
                              {tx(
                                `${session.actions} 动作 · ${session.screenshots} 截图`,
                                `${session.actions} actions · ${session.screenshots} screenshots`,
                              )}
                            </span>
                          </div>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => void toggleSessionActions(session.id)}
                          >
                            {isOpen ? tx("收起动作", "Hide actions") : tx("查看动作", "View actions")}
                          </Button>
                        </div>
                        {isOpen && (
                          <div className="mt-3 space-y-1 border-t border-border pt-2">
                            {actions.length === 0 ? (
                              <p className="text-xs text-muted-foreground">
                                {tx("该会话暂无操作记录。", "No actions recorded for this session.")}
                              </p>
                            ) : (
                              actions.map((action) => (
                                <div key={action.id} className="flex flex-wrap items-center gap-2 font-mono text-xs">
                                  <span>#{action.seq}</span>
                                  <span>{action.tool}</span>
                                  <Badge variant="outline">{action.effect}</Badge>
                                  <Badge variant="outline">{action.decision}</Badge>
                                  <span className="text-muted-foreground">{action.result}</span>
                                  {action.url && <span className="truncate text-muted-foreground">{action.url}</span>}
                                </div>
                              ))
                            )}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}
