import { useEffect, useId, useState } from "react";
import { AlertTriangle, CheckCircle2, CircleOff } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { fetchResidentProfileSettings, updateResidentProfileSettings,
  fetchVaultSettings, updateVaultSettings, type MissingOperatorBot, type SettingWarning, type VaultSettings } from "@/lib/api";
import { SettingWarnings } from "@/components/setting-warnings";
import { errorText } from "@/lib/use-action";

export function VaultSettingsSection() {
  const id = useId();
  const [settings, setSettings] = useState<VaultSettings | null>(null);
  const [loadError, setLoadError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [backend, setBackend] = useState<"files" | "obs-srv">("files");
  const [path, setPath] = useState("");
  const [obsUrl, setObsUrl] = useState("");
  const [token, setToken] = useState("");
  const [tokenFile, setTokenFile] = useState("");
  const [obsVault, setObsVault] = useState("");
  const [obsScope, setObsScope] = useState<"root" | "whole_vault">("root");
  const [obsRoot, setObsRoot] = useState("");
  const [writable, setWritable] = useState("");
  const [rulesFile, setRulesFile] = useState("");
  const [profileSource, setProfileSource] = useState("关于我.md");
  const [saving, setSaving] = useState(false);
  const [probing, setProbing] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);

  const apply = (value: VaultSettings) => {
    setSettings(value);
    setBackend(value.backend ?? "files");
    setPath(value.path ?? "");
    setObsUrl(value.obs_srv_url ?? "");
    setToken("");
    setTokenFile(value.obs_srv_token_file ?? "");
    setObsVault(value.obs_srv_vault ?? "");
    setObsScope(value.obs_srv_scope === "whole_vault" ? "whole_vault" : "root");
    setObsRoot(value.obs_srv_root ?? "");
    setWritable(value.writable.join(", "));
    setRulesFile(value.rules_file ?? "");
    setProfileSource(value.profile_source ?? "关于我.md");
  };

  useEffect(() => {
    let alive = true;
    fetchVaultSettings().then((value) => {
      if (alive) apply(value);
    }).catch((err: unknown) => {
      if (alive) setLoadError(errorText(err));
    });
    return () => { alive = false; };
  }, [attempt]);

  useEffect(() => {
    if (!saved) return;
    const timer = setTimeout(() => setSaved(false), 2000);
    return () => clearTimeout(timer);
  }, [saved]);

  const testConnection = async () => {
    setProbing(true);
    setError("");
    try {
      const value = await fetchVaultSettings({ probe: true });
      setSettings((current) => current ? { ...current, probe: value.probe ?? null } : value);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setProbing(false);
    }
  };

  const save = async (body: Parameters<typeof updateVaultSettings>[0]) => {
    setSaving(true);
    setError("");
    setSaved(false);
    try {
      apply(await updateVaultSettings(body));
      setSaved(true);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  const Icon = settings?.problem ? AlertTriangle : settings?.configured ? CheckCircle2 : CircleOff;
  const status = settings?.problem || (!settings?.configured
    ? "Not configured: agents have no vault."
    : settings.backend === "obs-srv"
      ? "Configured: an obs-srv server; it makes its own commit for each write."
    : settings.git
      ? "Configured: a git repository; each write is a commit."
      : "Configured: not a git repository; writes are not committed.");

  return (
    <Card className="min-w-0 p-5">
      {loadError ? (
        <div className="space-y-3">
          <p role="alert" className="break-words text-sm text-destructive">{loadError}</p>
          <Button variant="outline" onClick={() => { setLoadError(""); setAttempt((n) => n + 1); }}>
            Retry
          </Button>
        </div>
      ) : !settings ? (
        <p role="status" className="text-sm text-muted-foreground">Loading…</p>
      ) : (
        <form className="space-y-4" onSubmit={(event) => {
          event.preventDefault();
          if (!saving) void save({
            ...(backend === "obs-srv" ? {
              backend: "obs-srv" as const,
              obs_srv_url: obsUrl.trim(),
              obs_srv_vault: obsVault.trim() || null,
              // The scope is always chosen: a folder, or the whole vault (never implied by an empty folder).
              ...(obsScope === "whole_vault"
                ? { obs_srv_root: null, obs_srv_scope: "whole_vault" as const }
                : { obs_srv_root: obsRoot.trim() || null }),
              // The token is write-only: a typed one replaces the stored token or file; with neither typed the
              // server keeps what it has.
              ...(token.trim() ? { obs_srv_token: token.trim() }
                : tokenFile.trim() ? { obs_srv_token_file: tokenFile.trim() } : {}),
            } : { path: path.trim() || null }),
            writable: writable.split(",").map((folder) => folder.trim()).filter(Boolean),
            rules_file: rulesFile.trim() || null,
            // Omit the default so an older vault without a profile can still be saved.
            ...(profileSource.trim() && profileSource.trim() !== "关于我.md"
              ? { profile_source: profileSource.trim() } : {}),
            ...(settings.manager_read ? { manager_read: true } : {}),
            ...(backend === "files" && path.trim() && settings.worktree_root ? { worktree_root: settings.worktree_root } : {}),
          });
        }}>
          <p role={settings.problem ? "alert" : "status"}
             className={`flex items-start gap-2 break-words text-sm ${settings.problem ? "text-destructive" : "text-muted-foreground"}`}>
            <Icon aria-hidden="true" className="h-4 w-4 shrink-0" />
            <span className="min-w-0">{status}</span>
          </p>
          {settings.backend === "obs-srv" && (
            <div className="space-y-1 text-xs text-muted-foreground">
              {settings.obs_srv_url && (
                <p className="break-all">
                  Backend address:{" "}
                  <code className="font-mono text-foreground">{settings.obs_srv_url}</code>
                </p>
              )}
              <p className="break-words">
                {settings.obs_srv_scope === "whole_vault"
                  ? "Scope: the whole vault, including personal areas."
                  : settings.obs_srv_scope === "root" && settings.obs_srv_root
                    ? `Scope: the folder ${settings.obs_srv_root} only.`
                    : "Scope: not configured. Choose a folder, or the whole vault, and save."}
              </p>
            </div>
          )}
          <div className="space-y-1.5">
            <label htmlFor={`${id}-backend`} className="text-xs font-medium text-muted-foreground">Backend</label>
            <select id={`${id}-backend`} value={backend} disabled={saving}
                    onChange={(event) => setBackend(event.target.value as "files" | "obs-srv")}
                    className="h-9 w-full rounded-md border border-input bg-background px-3 text-sm">
              <option value="files">Local folder</option>
              <option value="obs-srv">obs-srv server</option>
            </select>
          </div>
          {backend === "files" ? (
            <div className="space-y-1.5">
              <label htmlFor={`${id}-path`} className="text-xs font-medium text-muted-foreground">Vault folder</label>
              <Input id={`${id}-path`} value={path} onChange={(event) => setPath(event.target.value)}
                     placeholder="/absolute/path/to/vault" disabled={saving} aria-describedby={`${id}-path-help`} />
              <p id={`${id}-path-help`} className="text-xs text-muted-foreground">Absolute path to the vault folder on the server.</p>
            </div>
          ) : (<>
            <div className="space-y-1.5">
              <label htmlFor={`${id}-url`} className="text-xs font-medium text-muted-foreground">obs-srv URL</label>
              <Input id={`${id}-url`} value={obsUrl} onChange={(event) => setObsUrl(event.target.value)}
                     placeholder="http://127.0.0.1:8080" disabled={saving} />
            </div>
            <div className="space-y-1.5">
              <label htmlFor={`${id}-token`} className="text-xs font-medium text-muted-foreground">obs-srv token</label>
              <Input id={`${id}-token`} type="password" autoComplete="new-password" value={token}
                     onChange={(event) => setToken(event.target.value)} disabled={saving}
                     placeholder={settings.token_configured ? "Configured; type a new token to replace it" : "Paste the key's token"}
                     aria-describedby={`${id}-token-help`} />
              <p id={`${id}-token-help`} className="text-xs text-muted-foreground">
                {settings.token_configured ? "A token is configured. " : "No token yet. "}
                The token is write-only: it is never shown again. Create a key with
                {" "}<code>obs-cli admin key add --user looper --name looper --vault default</code>.
              </p>
            </div>
            <div className="space-y-1.5">
              <label htmlFor={`${id}-token-file`} className="text-xs font-medium text-muted-foreground">Token file</label>
              <Input id={`${id}-token-file`} value={tokenFile} onChange={(event) => setTokenFile(event.target.value)}
                     placeholder="/absolute/path/to/token-file" disabled={saving} aria-describedby={`${id}-token-file-help`} />
              <p id={`${id}-token-file-help`} className="text-xs text-muted-foreground">
                Alternative to the token: an absolute path to a file holding it. Use one of the two; a typed token replaces the file.
              </p>
            </div>
            <div className="space-y-1.5">
              <label htmlFor={`${id}-obs-vault`} className="text-xs font-medium text-muted-foreground">obs-srv vault</label>
              <Input id={`${id}-obs-vault`} value={obsVault} onChange={(event) => setObsVault(event.target.value)}
                     placeholder="default" disabled={saving} aria-describedby={`${id}-obs-vault-help`} />
              <p id={`${id}-obs-vault-help`} className="text-xs text-muted-foreground">
                The vault to use when the key is bound to several. Optional for a key bound to one.
              </p>
            </div>
            <div className="space-y-1.5">
              <label htmlFor={`${id}-obs-scope`} className="text-xs font-medium text-muted-foreground">obs-srv scope</label>
              <select id={`${id}-obs-scope`} value={obsScope} disabled={saving}
                      onChange={(event) => setObsScope(event.target.value as "root" | "whole_vault")}
                      className="h-9 w-full rounded-md border border-input bg-background px-3 text-sm">
                <option value="root">One folder of the vault</option>
                <option value="whole_vault">The whole vault, including personal areas</option>
              </select>
              {obsScope === "root" ? (<>
                <label htmlFor={`${id}-obs-root`} className="text-xs font-medium text-muted-foreground">obs-srv root folder</label>
                <Input id={`${id}-obs-root`} value={obsRoot} onChange={(event) => setObsRoot(event.target.value)}
                       placeholder="codex-mem" disabled={saving} />
              </>) : (
                <p role="alert" className="text-xs text-destructive">
                  Looper will be able to read the whole vault, including personal areas.
                </p>
              )}
            </div>
            <ObsSrvProbe id={id} settings={settings} token={token} probing={probing} disabled={saving || probing}
                         onTest={() => void testConnection()} />
          </>)}
          <div className="space-y-1.5">
            <label htmlFor={`${id}-writable`} className="text-xs font-medium text-muted-foreground">Writable folders</label>
            <Input id={`${id}-writable`} value={writable} onChange={(event) => setWritable(event.target.value)}
                   placeholder="codex-mem" disabled={saving} aria-describedby={`${id}-writable-help`} />
            <p id={`${id}-writable-help`} className="text-xs text-muted-foreground">
              Folders inside the vault that agents may write, comma-separated. Empty: read only. Personal notes stay out of this list.
            </p>
          </div>
          <div className="space-y-1.5">
            <label htmlFor={`${id}-rules`} className="text-xs font-medium text-muted-foreground">Rules file</label>
            <Input id={`${id}-rules`} value={rulesFile} onChange={(event) => setRulesFile(event.target.value)}
                   placeholder="codex-mem/AGENTS.md" disabled={saving} aria-describedby={`${id}-rules-help`} />
            <p id={`${id}-rules-help`} className="text-xs text-muted-foreground">
              A note inside the vault with the rules the Planner follows in its closeout when a task ends. Optional.
            </p>
          </div>
          <div className="space-y-1.5">
            <label htmlFor={`${id}-profile`} className="text-xs font-medium text-muted-foreground">画像文件</label>
            <Input id={`${id}-profile`} value={profileSource} onChange={(event) => setProfileSource(event.target.value)}
                   placeholder="关于我.md" disabled={saving} aria-describedby={`${id}-profile-help`} />
            <p id={`${id}-profile-help`} className="text-xs text-muted-foreground">
              相对知识库根目录的一份 Markdown 笔记，例如 notes/profile.md。留空使用 关于我.md。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" disabled={saving}>{saving ? "Saving…" : "Save"}</Button>
            {settings.configured && <Button type="button" variant="outline" disabled={saving}
                                           onClick={() => void save({ path: null })}>Turn off</Button>}
            {saved && <span role="status" className="text-sm text-muted-foreground">Saved.</span>}
          </div>
          {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
        </form>
      )}
      {settings && !loadError && <ResidentProfileSwitch />}
    </Card>
  );
}

/** Drop a token the operator just typed. The stored token is not in the page. */
function redactToken(text: string, token: string): string {
  const secret = token.trim();
  if (!secret || !text.includes(secret)) return text;
  const cleaned = text.split(secret).join("").replace(/\s+/g, " ").trim();
  return cleaned || "The connection check failed.";
}

function ObsSrvProbe({ id, settings, token, probing, disabled, onTest }: {
  id: string;
  settings: VaultSettings;
  token: string;
  probing: boolean;
  disabled: boolean;
  onTest: () => void;
}) {
  const probe = settings.probe ?? null;
  const canTest = settings.configured && settings.backend === "obs-srv";
  const failed = probe !== null && !probe.ok;
  const passed = probe !== null && probe.ok;
  const probeError = failed ? redactToken(probe.problem ?? "", token) || "The connection check failed." : "";
  const ProbeIcon = failed ? AlertTriangle : passed ? CheckCircle2 : CircleOff;
  return (
    <div aria-labelledby={`${id}-probe`} className="space-y-2 rounded-md border border-border bg-muted/30 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p id={`${id}-probe`} className="text-xs font-medium text-foreground">Connection check</p>
        <Badge variant={passed ? "success" : failed ? "destructive" : "outline"}>
          {passed ? "Connected" : failed ? "Failed" : "Not tested"}
        </Badge>
      </div>
      <p role={failed ? "alert" : "status"}
         className={`flex items-start gap-2 break-words text-xs ${failed ? "text-destructive" : "text-muted-foreground"}`}>
        <ProbeIcon aria-hidden="true" className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0">
          {failed
            ? probeError
            : passed
              ? `Connected${settings.obs_srv_url ? ` to ${settings.obs_srv_url}` : ""}. Token and vault accepted.`
              : "Not tested yet. Checks the saved obs-srv connection without saving form edits."}
        </span>
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" disabled={disabled || !canTest} onClick={onTest}>
          {probing ? "Testing…" : "Test connection"}
        </Button>
        {!canTest && (
          <span className="text-xs text-muted-foreground">
            Save a valid obs-srv configuration first to test the connection.
          </span>
        )}
      </div>
    </div>
  );
}

function ResidentProfileSwitch() {
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [isolation, setIsolation] = useState<string | null>(null);
  const [missingBots, setMissingBots] = useState<MissingOperatorBot[]>([]);
  const [warnings, setWarnings] = useState<SettingWarning[]>([]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let alive = true;
    fetchResidentProfileSettings().then((value) => {
      if (alive) {
        setEnabled(value.enabled);
        setIsolation(value.group_isolation_reason);
        setMissingBots(value.missing_operator_ids ?? []);
        setError("");
      }
    }).catch((err: unknown) => { if (alive) setError(errorText(err)); });
    return () => { alive = false; };
  }, [attempt]);
  const save = async (next: boolean) => {
    if (!confirm(next
      ? "开启管家画像？这会在你自己的主会话中加入画像内容，并且群聊回合不再进入主会话：每个群有自己的会话，只看得到该群的对话，看不到你的私聊。私聊仍在主会话；已保存为开启的会话检索会随之生效。"
      : "关闭管家画像？后续主会话回合不再加入画像。资料开启过之后，只有「资料关闭」且「主会话已开启新会话」，群聊回合才会回到主会话。"
        + "\nOnce the profile has been on, group turns return to main only when the profile is off AND main has started a new session.")) return;
    setSaving(true);
    setError("");
    try {
      const view = await updateResidentProfileSettings(next);
      setEnabled(view.enabled);
      setIsolation(view.group_isolation_reason);
      setMissingBots(view.missing_operator_ids ?? []);
      setWarnings(next ? (view.warnings ?? []) : []);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  };
  return <div className="mt-5 space-y-2 border-t border-border pt-4">
    <div className="flex items-center justify-between gap-3">
      <div className="space-y-1">
        <p className="text-sm font-medium">管家常驻画像</p>
        <p className="text-xs text-muted-foreground">默认关闭。开启后，管家在你自己的会话中使用编译后的画像，同时群聊回合不再进入主会话（群里看不到你的私聊）。</p>
        {isolation === "main_holds_profile" && <p className="text-xs text-muted-foreground">群聊回合仍与主会话隔离：主会话当前还保留着画像。在主会话发送 /new 开启新会话后才会恢复。</p>}
        {isolation === "profile_on" && <p className="text-xs text-muted-foreground">群聊回合已与主会话隔离：画像已开启。</p>}
      </div>
      <Switch label="管家常驻画像" checked={enabled ?? false} disabled={enabled === null || saving}
              onChange={(next) => void save(next)} />
    </div>
    {enabled && missingBots.length > 0 && (
      <div role="alert" className="space-y-1 text-sm text-muted-foreground">
        <p>以下机器人没有设置「My ID」：画像开启后，你在这些群里的消息也会进入受限共享会话，只能使用 Looper 的平台工具。</p>
        <ul className="list-disc space-y-1 pl-5">
          {missingBots.map((bot) => (
            <li key={bot.channel_id} className="break-words">{bot.name} ({bot.channel_type})</li>
          ))}
        </ul>
        <p>请在<a href="#settings/channels" className="text-primary hover:underline">Settings → Channels</a>为机器人设置 My ID。</p>
      </div>
    )}
    <SettingWarnings warnings={warnings} />
    {error && <div className="space-y-2">
      <p role="alert" className="break-words text-sm text-destructive">{error}</p>
      {enabled === null && <Button type="button" variant="outline" onClick={() => setAttempt((n) => n + 1)}>重试画像设置</Button>}
    </div>}
  </div>;
}
