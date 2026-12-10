import { useCallback, useEffect, useId, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { callV1, confirmV1, type V1PendingConfirmation } from "@/lib/v1";
import { errorText } from "@/lib/use-action";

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

function parseHosts(raw: string): string[] {
  return raw
    .split(/[\n,]/)
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
}

function formatHosts(hosts: string[]): string {
  return hosts.join(", ");
}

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

async function saveBootstrapSettings(changes: Partial<BrowserSettingsView>): Promise<BrowserSettingsView> {
  const result = await callV1<BrowserSettingsView>("/api/v1/system/capability_settings", {
    capability: "browser",
    action: "update",
    changes,
  });
  if ("status" in result) {
    throw new Error(result.impact);
  }
  return result;
}

const LOGIN_BADGE_VARIANT: Record<LoginState, "secondary" | "default" | "destructive"> = {
  never: "secondary",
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
  const [enabledDraft, setEnabledDraft] = useState(false);
  const [retentionDraft, setRetentionDraft] = useState("7");
  const [settingsBusy, setSettingsBusy] = useState(false);
  const [settingsError, setSettingsError] = useState("");
  const [settingsSaved, setSettingsSaved] = useState(false);
  const [confirmToggle, setConfirmToggle] = useState(false);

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
  }, [applyProfile]);

  const loadAll = useCallback(async () => {
    setSettingsError("");
    try {
      const current = await fetchBootstrapSettings();
      setSettings(current);
      setEnabledDraft(current.enabled);
      setRetentionDraft(String(current.retention_days));
      if (current.enabled) {
        await loadEnabledState();
      } else {
        setProfile(null);
        setSessions([]);
      }
    } catch (err) {
      setSettingsError(errorText(err));
    }
  }, [loadEnabledState]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const saveSettings = async () => {
    const parsedRetention = Number.parseInt(retentionDraft.trim(), 10);
    if (!Number.isInteger(parsedRetention) || parsedRetention < 1 || parsedRetention > 3650) {
      setSettingsError("Retention days must be a whole number from 1 to 3650.");
      setConfirmToggle(false);
      return;
    }
    setSettingsBusy(true);
    setSettingsError("");
    setSettingsSaved(false);
    try {
      const updated = await saveBootstrapSettings({
        enabled: enabledDraft,
        retention_days: parsedRetention,
      });
      setSettings(updated);
      setEnabledDraft(updated.enabled);
      setRetentionDraft(String(updated.retention_days));
      setSettingsSaved(true);
      setConfirmToggle(false);
      if (updated.enabled) {
        await loadEnabledState();
      } else {
        setProfile(null);
        setSessions([]);
      }
    } catch (err) {
      setSettingsError(errorText(err));
    } finally {
      setSettingsBusy(false);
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
    (enabledDraft !== settings.enabled || retentionDraft.trim() !== String(settings.retention_days));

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
                    disabled={settingsBusy || confirmToggle}
                    onChange={(checked) => {
                      setEnabledDraft(checked);
                      setSettingsSaved(false);
                    }}
                  />
                  <span className="text-sm font-medium">Enable managed browser</span>
                </div>
                <Badge variant={settings.enabled ? "default" : "secondary"}>
                  Saved: {settings.enabled ? "Enabled" : "Disabled"}
                </Badge>
              </div>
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
                  disabled={settingsBusy || confirmToggle}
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
                  disabled={settingsBusy || !settingsDirty || confirmToggle}
                  onClick={() => setConfirmToggle(true)}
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

      {confirmToggle && (
        <ConfirmDialog
          title="Confirm browser settings"
          onClose={() => {
            if (!settingsBusy) setConfirmToggle(false);
          }}
        >
          <p className="text-sm">
            {enabledDraft
              ? `Enable Mode A managed browser with ${retentionDraft.trim()} day screenshot retention?`
              : "Disable managed browser? All browser tools and /api/v1/browser/* endpoints will be hidden."}
          </p>
          <div className="flex gap-2">
            <Button type="button" disabled={settingsBusy} onClick={() => void saveSettings()}>
              {settingsBusy ? "Saving…" : "Confirm"}
            </Button>
            <Button type="button" variant="outline" disabled={settingsBusy} onClick={() => setConfirmToggle(false)}>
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
                            <Badge variant={session.state === "open" ? "default" : "secondary"}>{session.state}</Badge>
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
