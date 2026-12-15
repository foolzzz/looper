import { useCallback, useEffect, useId, useState } from "react";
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
  kind: string;
  effect: string;
  level: string;
  decision: string;
  result: string;
  screenshots: string[];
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
          <CardTitle>Managed Browser (Mode A)</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <p className="text-sm text-muted-foreground">
            Runs an isolated Chromium profile under the server runtime root with pipe transport, password masking,
            domain allowlists, and fail-closed action auditing. Off by default; while off, no browser tools or API
            endpoints are exposed.
          </p>
          {settings ? (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div className="flex items-center gap-3">
                  <Switch
                    label="Enable managed browser"
                    checked={enabledDraft}
                    disabled={settingsBusy || pendingSettingsConfirm !== null}
                    onChange={(checked) => {
                      setEnabledDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <div>
                    <span className="text-sm font-medium">Enable managed browser</span>
                    <span className="ml-2 text-xs text-muted-foreground">Mode A · 托管浏览器</span>
                  </div>
                </div>
                <Badge variant={settings.enabled ? "default" : "outline"}>
                  Saved: {settings.enabled ? "Enabled" : "Disabled"}
                </Badge>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-4 border-t border-border/60 pt-3">
                <div className="flex items-center gap-3">
                  <Switch
                    label="接管本地 Chrome"
                    checked={userChromeDraft}
                    disabled={settingsBusy || pendingSettingsConfirm !== null}
                    onChange={(checked) => {
                      setUserChromeDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <div>
                    <span className="text-sm font-medium">接管本地 Chrome</span>
                    <span className="ml-2 text-xs text-muted-foreground">Mode B · 复用当前登录态</span>
                  </div>
                </div>
                <Badge variant={settings.user_chrome ? "default" : "outline"}>
                  {settings.user_chrome ? "已开启" : "未开启"}
                </Badge>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-4 border-t border-border/60 pt-3">
                <div className="flex items-center gap-3">
                  <Switch
                    label="macOS 原生桌面控制 Computer Use"
                    checked={desktopDraft}
                    disabled={settingsBusy || pendingSettingsConfirm !== null}
                    onChange={(checked) => {
                      setDesktopDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <div>
                    <span className="text-sm font-medium">macOS 原生桌面控制 Computer Use</span>
                    <span className="ml-2 text-xs text-muted-foreground">Mode C · 需同时开启 Mode A</span>
                  </div>
                </div>
                <Badge variant={settings.desktop ? "default" : "outline"}>
                  {settings.desktop ? "已开启" : "未开启"}
                </Badge>
              </div>
              {desktopServiceBridge && (
                <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border bg-muted/30 p-3">
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2 text-sm font-medium">
                      <span>本地桌面控制守护进程 (looper desktop-service)</span>
                      <Badge variant={daemonStatus?.running ? "default" : "outline"}>
                        {daemonStatus?.running ? "运行中" : "未启动"}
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
                        停止桌面服务
                      </Button>
                    ) : (
                      <Button
                        type="button"
                        size="sm"
                        disabled={daemonBusy}
                        onClick={() => void toggleDaemon("start")}
                      >
                        启动桌面服务
                      </Button>
                    )}
                  </div>
                </div>
              )}
              <div className="max-w-xs space-y-1.5">
                <label htmlFor={retentionId} className="text-sm font-medium">
                  Audit screenshot retention (days)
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
                <p className="text-xs text-muted-foreground">Default 7 days; total audit storage is capped at 2 GiB.</p>
              </div>
              <div className="flex flex-wrap items-center gap-3">
                <Button
                  type="button"
                  disabled={settingsBusy || !settingsDirty || pendingSettingsConfirm !== null}
                  onClick={() => void saveSettings()}
                >
                  Save browser settings
                </Button>
                {settingsSaved && (
                  <p role="status" className="text-sm text-muted-foreground">
                    Saved
                  </p>
                )}
              </div>
            </div>
          ) : (
            !settingsError && (
              <p role="status" className="text-sm text-muted-foreground">
                Loading browser settings…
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
                  Retry
                </Button>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      {pendingSettingsConfirm && (
        <ConfirmDialog
          title="Confirm browser settings"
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
              {settingsBusy ? "Saving…" : "Confirm"}
            </Button>
            <Button
              type="button"
              variant="outline"
              disabled={settingsBusy}
              onClick={() => setPendingSettingsConfirm(null)}
            >
              Cancel
            </Button>
          </div>
        </ConfirmDialog>
      )}

      {settings?.enabled && (
        <>
          <Card className="min-w-0">
            <CardHeader>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle>Profile Policy (profile-a)</CardTitle>
                {profile && (
                  <Badge variant={LOGIN_BADGE_VARIANT[profile.login_state]}>
                    Login: {profile.login_state}
                  </Badge>
                )}
              </div>
            </CardHeader>
            <CardContent className="space-y-4">
              {profile ? (
                <div className="space-y-4">
                  <div className="grid gap-4 md:grid-cols-2">
                    <div className="space-y-1.5">
                      <label htmlFor={allowedHostsId} className="text-sm font-medium">
                        Allowed hosts (comma-separated)
                      </label>
                      <Input
                        id={allowedHostsId}
                        value={allowedHosts}
                        placeholder="docs.internal.example, app.internal.example"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setAllowedHosts(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={writePolicyId} className="text-sm font-medium">
                        Write policy
                      </label>
                      <select
                        id={writePolicyId}
                        value={writePolicy}
                        disabled={profileBusy}
                        onChange={(event) => {
                          setWritePolicy(event.target.value as WritePolicy);
                          setProfileSaved(false);
                        }}
                        className="block h-9 w-full rounded-md border border-input bg-background px-3 py-1 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:min-h-11 pointer-coarse:text-base"
                      >
                        <option value="read_only">read_only (default)</option>
                        <option value="confirm_each">confirm_each</option>
                        <option value="allowlist">allowlist (submit/activate still confirm)</option>
                      </select>
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={writeHostsId} className="text-sm font-medium">
                        Write hosts (for allowlist policy)
                      </label>
                      <Input
                        id={writeHostsId}
                        value={writeHosts}
                        placeholder="app.internal.example"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setWriteHosts(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={loginUrlId} className="text-sm font-medium">
                        Login URL
                      </label>
                      <Input
                        id={loginUrlId}
                        value={loginUrl}
                        placeholder="https://sso.internal.example/login"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setLoginUrl(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor={loginHostsId} className="text-sm font-medium">
                        Login hosts (triggers login_expired)
                      </label>
                      <Input
                        id={loginHostsId}
                        value={loginHosts}
                        placeholder="sso.internal.example"
                        disabled={profileBusy}
                        onChange={(event) => {
                          setLoginHosts(event.target.value);
                          setProfileSaved(false);
                        }}
                      />
                    </div>
                    <div className="flex min-h-11 items-center gap-3 pt-5">
                      <Switch
                        label="Allow external HTTPS reads"
                        checked={externalWeb}
                        disabled={profileBusy}
                        onChange={(checked) => {
                          setExternalWeb(checked);
                          setProfileSaved(false);
                        }}
                      />
                      <span className="text-sm">Allow external HTTPS reads</span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-3">
                    <Button type="button" disabled={profileBusy} onClick={() => void saveProfile()}>
                      Save profile policy
                    </Button>
                    <Button type="button" variant="outline" disabled={profileBusy} onClick={() => void markLoginComplete()}>
                      Mark login complete
                    </Button>
                    {profileSaved && (
                      <p role="status" className="text-sm text-muted-foreground">
                        Profile saved
                      </p>
                    )}
                  </div>
                </div>
              ) : (
                !profileError && (
                  <p role="status" className="text-sm text-muted-foreground">
                    Loading profile…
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
              title="Confirm profile policy change"
              onClose={() => {
                if (!profileBusy) setPendingProfileConfirm(null);
              }}
            >
              <p className="whitespace-pre-wrap break-words text-sm">{pendingProfileConfirm.impact}</p>
              <div className="flex gap-2">
                <Button type="button" disabled={profileBusy} onClick={() => void saveProfile(pendingProfileConfirm)}>
                  {profileBusy ? "Saving…" : "Confirm"}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  disabled={profileBusy}
                  onClick={() => setPendingProfileConfirm(null)}
                >
                  Cancel
                </Button>
              </div>
            </ConfirmDialog>
          )}

          <Card className="min-w-0">
            <CardHeader>
              <CardTitle>Project Browser Access</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <p className="text-xs text-muted-foreground">
                Tasks inherit browser access only when initiated by the operator and enabled on their project.
              </p>
              {projectsError && (
                <p role="alert" className="break-words text-sm text-destructive">
                  {projectsError}
                </p>
              )}
              {projects.length === 0 ? (
                <p className="text-sm text-muted-foreground">No projects found.</p>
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
                            label={`Enable browser for ${proj.name}`}
                            checked={enabled}
                            disabled={projectBusy || pendingProjectConfirm !== null}
                            onChange={(checked) => void toggleProjectBrowser(proj.project_id, checked)}
                          />
                          <Badge variant={enabled ? "default" : "outline"}>{enabled ? "On" : "Off"}</Badge>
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
              title="Confirm project browser access"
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
                  {projectBusy ? "Saving…" : "Confirm"}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  disabled={projectBusy}
                  onClick={() => setPendingProjectConfirm(null)}
                >
                  Cancel
                </Button>
              </div>
            </ConfirmDialog>
          )}

          {settings.desktop && (desktopPendingGrants.length > 0 || desktopPendingConfirmations.length > 0) && (
            <Card className="min-w-0">
              <CardHeader>
                <CardTitle>待审批桌面控制请求 (Mode C)</CardTitle>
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
                      <Badge variant="outline">应用授权</Badge>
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
                        批准
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={desktopDecisionBusy !== null}
                        onClick={() => void decideDesktopGrant(item, "reject")}
                      >
                        拒绝
                      </Button>
                    </div>
                  </div>
                ))}
                {desktopPendingConfirmations.map((item) => (
                  <div key={item.confirmation_id} className="space-y-2 rounded-md border border-border p-3 text-sm">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline">操作确认</Badge>
                      <span className="font-mono text-xs">{item.bundle_id}</span>
                      <Badge variant="outline">{item.effect}</Badge>
                      {item.role && <span className="font-mono text-xs text-muted-foreground">{item.role}</span>}
                      {item.ref && <span className="font-mono text-xs text-muted-foreground">[{item.ref}]</span>}
                      {item.is_secure && <Badge variant="destructive">敏感输入</Badge>}
                      {item.requires_foreground && <Badge variant="outline">需切前台</Badge>}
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
                        批准
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={desktopDecisionBusy !== null}
                        onClick={() => void decideDesktopConfirmation(item, "reject")}
                      >
                        拒绝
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
                <CardTitle>Pending Browser Write Confirmations</CardTitle>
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
                        Approve
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={actionDecisionBusy !== null}
                        onClick={() => void decidePendingAction(item, "decline")}
                      >
                        Decline
                      </Button>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}

          <Card className="min-w-0">
            <CardHeader>
              <CardTitle>Recent Browser Sessions</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              {auditError && (
                <p role="alert" className="break-words text-sm text-destructive">
                  {auditError}
                </p>
              )}
              {sessions.length === 0 ? (
                <p className="text-sm text-muted-foreground">No browser sessions recorded yet.</p>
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
                              {session.actions} actions · {session.screenshots} screenshots
                            </span>
                          </div>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => void toggleSessionActions(session.id)}
                          >
                            {isOpen ? "Hide actions" : "View actions"}
                          </Button>
                        </div>
                        {isOpen && (
                          <div className="mt-3 space-y-1 border-t border-border pt-2">
                            {actions.length === 0 ? (
                              <p className="text-xs text-muted-foreground">No actions recorded for this session.</p>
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
