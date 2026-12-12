import { useCallback, useEffect, useId, useMemo, useState } from "react";
import { Bell, Check, Copy, Loader2, QrCode, RefreshCw, ShieldAlert, Smartphone, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { LABEL, Row } from "@/components/registry-ui";
import {
  configureMobilePush,
  createMobilePairingCode,
  fetchMobileDevices,
  fetchMobilePushStatus,
  revokeMobileDevice,
  testMobilePush,
  updateMobileDevice,
  type MobileDevice,
  type MobileDeviceScope,
  type MobileDevicesList,
  type MobilePairingPayload,
  type MobilePushEnvironment,
  type MobilePushEventKey,
  type MobilePushStatus,
  type MobilePushTestResult,
} from "@/lib/api";
import { encodeQrMatrix } from "@/lib/qr-svg";
import { errorText, useAction } from "@/lib/use-action";

const PUSH_EVENT_LABELS: { key: MobilePushEventKey; label: string; hint: string }[] = [
  { key: "gate_opened", label: "User Gate opened", hint: "Tasks waiting for your decision" },
  { key: "client_confirm", label: "API client confirmation", hint: "Pending high-risk client requests" },
  { key: "cost_hold", label: "Spend hold triggered", hint: "Budget cap reached" },
  { key: "task_completed", label: "Task completed", hint: "Background tasks that finished" },
  { key: "oncall_alert", label: "Oncall alert", hint: "Escalated incident notifications" },
];

function formatTimestamp(iso: string | null): string {
  if (!iso) return "never";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function CopyButton({ value, what }: { value: string; what: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };
  return (
    <Button type="button" size="sm" variant="outline" onClick={copy} aria-label={`Copy ${what}`}>
      {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
      {copied ? "Copied" : "Copy"}
    </Button>
  );
}

function PairingQrCard({
  pairing,
  onClear,
  onRegenerate,
  regenerating,
}: {
  pairing: MobilePairingPayload;
  onClear: () => void;
  onRegenerate: () => void;
  regenerating: boolean;
}) {
  const id = useId();
  const [secondsLeft, setSecondsLeft] = useState<number>(() => {
    const diff = Math.ceil((new Date(pairing.expires_at).getTime() - Date.now()) / 1000);
    return Number.isFinite(diff) ? Math.max(0, diff) : pairing.ttl_seconds;
  });

  useEffect(() => {
    const update = () => {
      const diff = Math.ceil((new Date(pairing.expires_at).getTime() - Date.now()) / 1000);
      setSecondsLeft(Number.isFinite(diff) ? Math.max(0, diff) : 0);
    };
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [pairing.expires_at]);

  const qr = useMemo(() => {
    try {
      return encodeQrMatrix(pairing.pairing_uri);
    } catch {
      return null;
    }
  }, [pairing.pairing_uri]);

  const expired = secondsLeft <= 0;

  return (
    <div
      className="space-y-4 rounded-lg border border-border bg-card p-4"
      data-testid="pairing-qr-card"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <QrCode className="h-4 w-4 text-primary" />
          <span className="text-sm font-medium">One-time pairing QR code</span>
          <Badge variant={expired ? "destructive" : "default"}>
            {expired ? "Expired" : `${secondsLeft}s left`}
          </Badge>
          <Badge variant="outline">{pairing.scope === "read_only" ? "Read-only" : "Full access"}</Badge>
        </div>
        <div className="flex items-center gap-2">
          <Button type="button" size="sm" variant="outline" onClick={onRegenerate} disabled={regenerating}>
            {regenerating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            Regenerate
          </Button>
          <Button type="button" size="sm" variant="ghost" onClick={onClear}>Dismiss</Button>
        </div>
      </div>

      <div className="grid gap-4 md:grid-cols-[200px_1fr]">
        <div className="flex items-center justify-center rounded-md border border-border bg-white p-2">
          {qr ? (
            <svg
              role="img"
              aria-label="Mobile pairing QR code"
              viewBox={`0 0 ${qr.size} ${qr.size}`}
              className={`h-44 w-44 ${expired ? "opacity-30" : ""}`}
              shapeRendering="crispEdges"
            >
              <rect width={qr.size} height={qr.size} fill="#ffffff" />
              <path d={qr.svgPath} fill="#0a0a0f" />
            </svg>
          ) : (
            <p className="p-3 text-center text-xs text-muted-foreground">
              QR payload too long; copy the pairing URI instead.
            </p>
          )}
        </div>

        <div className="min-w-0 space-y-3">
          <div className="space-y-1">
            <label htmlFor={`${id}-code`} className={LABEL}>One-time code</label>
            <div className="flex gap-2">
              <Input
                id={`${id}-code`}
                readOnly
                value={pairing.code}
                spellCheck={false}
                className="font-mono text-xs"
                onFocus={(e) => e.currentTarget.select()}
              />
              <CopyButton value={pairing.code} what="pairing code" />
            </div>
          </div>

          <div className="space-y-1">
            <label htmlFor={`${id}-uri`} className={LABEL}>Pairing URI</label>
            <div className="flex gap-2">
              <Input
                id={`${id}-uri`}
                readOnly
                value={pairing.pairing_uri}
                spellCheck={false}
                className="font-mono text-xs"
                onFocus={(e) => e.currentTarget.select()}
              />
              <CopyButton value={pairing.pairing_uri} what="pairing URI" />
            </div>
          </div>

          <p className="text-xs text-muted-foreground">
            Target server: <code className="font-mono">{pairing.server_url}</code> ({pairing.server_name}).
            Single-use; expires automatically after {pairing.ttl_seconds}s.
          </p>
        </div>
      </div>
    </div>
  );
}

function DeviceRow({ device, reload }: { device: MobileDevice; reload: () => Promise<void> }) {
  const action = useAction();

  const toggleScope = async () => {
    const next: MobileDeviceScope = device.scope === "full" ? "read_only" : "full";
    if (await action.run(() => updateMobileDevice({ device_id: device.device_id, scope: next }))) {
      await reload();
    }
  };

  const revoke = async () => {
    if (!confirm(`Revoke ${device.name}? Its token stops working immediately and live SSE streams are closed.`)) {
      return;
    }
    if (await action.run(() => revokeMobileDevice(device.device_id))) {
      await reload();
    }
  };

  return (
    <Row
      title={
        <div className="flex flex-wrap items-center gap-2">
          <Smartphone className="h-3.5 w-3.5 text-muted-foreground" />
          <span className={device.active ? "font-medium" : "font-medium text-muted-foreground line-through"}>
            {device.name}
          </span>
          <Badge variant="outline">{device.platform.toUpperCase()}</Badge>
          <Badge variant={device.scope === "full" ? "default" : "outline"}>
            {device.scope === "full" ? "Full" : "Read-only"}
          </Badge>
          {!device.active && <Badge variant="destructive">Revoked</Badge>}
          {device.active && device.has_push_token && (
            <Badge variant="success">Push: {device.push_provider}</Badge>
          )}
        </div>
      }
      actions={
        device.active ? (
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={toggleScope}
              disabled={action.busy}
              aria-label={`Switch scope for ${device.name}`}
            >
              {device.scope === "full" ? "Set read-only" : "Set full"}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={revoke}
              disabled={action.busy}
              aria-label={`Revoke device ${device.name}`}
              className="text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
            >
              <Trash2 className="h-3.5 w-3.5" /> Revoke
            </Button>
          </div>
        ) : undefined
      }
      below={action.error && <p role="alert" className="text-xs text-destructive">{action.error}</p>}
    >
      <p className="text-xs text-muted-foreground">
        ID <code className="font-mono">{device.device_id}</code>
        {device.os_version ? ` · OS ${device.os_version}` : ""}
        {device.app_version ? ` · App ${device.app_version}` : ""}
        {" · "}last seen {formatTimestamp(device.last_seen_at)}
        {device.revoked_at ? ` · revoked ${formatTimestamp(device.revoked_at)}` : ""}
      </p>
    </Row>
  );
}

function ApnsPushCard({
  status,
  onUpdated,
}: {
  status: MobilePushStatus;
  onUpdated: (next: MobilePushStatus) => void;
}) {
  const id = useId();
  const [enabled, setEnabled] = useState(status.enabled);
  const [environment, setEnvironment] = useState<MobilePushEnvironment>(status.environment);
  const [teamId, setTeamId] = useState(status.team_id);
  const [keyId, setKeyId] = useState(status.key_id);
  const [bundleId, setBundleId] = useState(status.bundle_id);
  const [p8Path, setP8Path] = useState(status.p8_key_path);
  const [events, setEvents] = useState<Record<MobilePushEventKey, boolean>>(status.events);
  const [savedNotice, setSavedNotice] = useState("");
  const [testResult, setTestResult] = useState<MobilePushTestResult | null>(null);
  const saveAction = useAction();
  const testAction = useAction();

  useEffect(() => {
    setEnabled(status.enabled);
    setEnvironment(status.environment);
    setTeamId(status.team_id);
    setKeyId(status.key_id);
    setBundleId(status.bundle_id);
    setP8Path(status.p8_key_path);
    setEvents(status.events);
  }, [status]);

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setSavedNotice("");
    const ok = await saveAction.run(async () => {
      const updated = await configureMobilePush({
        enabled,
        environment,
        team_id: teamId.trim(),
        key_id: keyId.trim(),
        bundle_id: bundleId.trim(),
        p8_key_path: p8Path.trim(),
        events,
      });
      onUpdated(updated);
      setSavedNotice("APNs configuration saved.");
    });
    if (!ok) setSavedNotice("");
  };

  const runTest = async (dryRun: boolean) => {
    setTestResult(null);
    await testAction.run(async () => {
      setTestResult(await testMobilePush({ dry_run: dryRun }));
    });
  };

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-2 text-base text-foreground">
              <Bell className="h-4 w-4 text-primary" />
              Direct APNs Push (HTTP/2 ES256)
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              Host connects directly to Apple APNs using your local <code className="font-mono">.p8</code> key (chmod 600 inside runtime root). Key contents are never returned by the API.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant={status.configured ? "success" : "outline"}>
              {status.configured ? "Key verified" : "Not configured"}
            </Badge>
            <Badge variant="outline">
              24h: {status.stats_24h.sent} sent / {status.stats_24h.failed} failed
            </Badge>
            <Badge variant="outline">{status.active_push_devices} push device(s)</Badge>
          </div>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        {!status.h2_available && (
          <div className="flex items-start gap-2 rounded-md border border-border bg-muted/40 p-3 text-xs text-muted-foreground">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-warning" />
            <span>
              Optional package <code className="font-mono">h2</code> is not installed in this Python environment. Install{" "}
              <code className="font-mono">h2</code> to send live HTTP/2 pushes to Apple APNs.
            </span>
          </div>
        )}
        {status.p8_key_error && (
          <p role="alert" className="text-xs text-destructive">
            .p8 key check: {status.p8_key_error}
          </p>
        )}

        <form onSubmit={save} className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border px-3 py-2">
            <div>
              <p className="text-sm font-medium">Enable direct APNs notifications</p>
              <p className="text-xs text-muted-foreground">
                Privacy-safe alerts only (title, event kind, entity ID — never raw code or logs).
              </p>
            </div>
            <Switch checked={enabled} onChange={setEnabled} label="Enable direct APNs notifications" />
          </div>

          <div className="grid gap-3 md:grid-cols-2">
            <div className="space-y-1">
              <label htmlFor={`${id}-team`} className={LABEL}>Apple Team ID</label>
              <Input
                id={`${id}-team`}
                value={teamId}
                onChange={(e) => setTeamId(e.target.value)}
                placeholder="ABCDE12345"
                maxLength={10}
                className="font-mono"
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-key`} className={LABEL}>APNs Key ID</label>
              <Input
                id={`${id}-key`}
                value={keyId}
                onChange={(e) => setKeyId(e.target.value)}
                placeholder="12345ABCDE"
                maxLength={10}
                className="font-mono"
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-bundle`} className={LABEL}>iOS Bundle ID</label>
              <Input
                id={`${id}-bundle`}
                value={bundleId}
                onChange={(e) => setBundleId(e.target.value)}
                placeholder="com.example.looper"
                className="font-mono"
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-env`} className={LABEL}>APNs Environment</label>
              <div className="flex gap-2">
                {(["production", "sandbox"] as const).map((env) => (
                  <Button
                    key={env}
                    type="button"
                    size="sm"
                    variant={environment === env ? "default" : "outline"}
                    onClick={() => setEnvironment(env)}
                  >
                    {env === "production" ? "Production (TestFlight)" : "Sandbox (Xcode)"}
                  </Button>
                ))}
              </div>
            </div>
          </div>

          <div className="space-y-1">
            <label htmlFor={`${id}-p8`} className={LABEL}>.p8 Key Path (inside runtime root, chmod 600)</label>
            <Input
              id={`${id}-p8`}
              value={p8Path}
              onChange={(e) => setP8Path(e.target.value)}
              placeholder="apns/AuthKey_12345ABCDE.p8"
              className="font-mono text-xs"
            />
          </div>

          <div className="space-y-2">
            <span className={LABEL}>Push events</span>
            <div className="grid gap-2 sm:grid-cols-2">
              {PUSH_EVENT_LABELS.map((item) => (
                <div key={item.key} className="flex items-center justify-between gap-2 rounded-md border border-border px-3 py-2">
                  <div className="min-w-0">
                    <p className="text-xs font-medium">{item.label}</p>
                    <p className="text-[11px] text-muted-foreground">{item.hint}</p>
                  </div>
                  <Switch
                    checked={Boolean(events[item.key])}
                    onChange={(checked) => setEvents((prev) => ({ ...prev, [item.key]: checked }))}
                    label={item.label}
                  />
                </div>
              ))}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button type="submit" size="sm" disabled={saveAction.busy}>
              {saveAction.busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              Save APNs settings
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void runTest(true)}
              disabled={testAction.busy}
            >
              Dry-run push check
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void runTest(false)}
              disabled={testAction.busy}
            >
              Send test push
            </Button>
          </div>

          {savedNotice && <p className="text-xs text-muted-foreground">{savedNotice}</p>}
          {saveAction.error && <p role="alert" className="text-xs text-destructive">{saveAction.error}</p>}
          {testAction.error && <p role="alert" className="text-xs text-destructive">{testAction.error}</p>}
          {testResult && (
            <p className="text-xs text-muted-foreground" data-testid="push-test-result">
              {testResult.dry_run ? "Dry-run" : "Live"} test: attempted {testResult.attempted}, sent {testResult.sent}, failed {testResult.failed}, skipped {testResult.skipped}.
            </p>
          )}
        </form>
      </CardContent>
    </Card>
  );
}

function RemoteAccessGuideCard() {
  const cfCmd = "cloudflared tunnel --url http://127.0.0.1:8767";
  const tsCmd = "tailscale serve --bg 8767";
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base text-foreground">Secure Remote Access (HTTPS Required)</CardTitle>
        <p className="text-xs text-muted-foreground">
          Keep <code className="font-mono">looper serve</code> bound to <code className="font-mono">127.0.0.1</code>.
          Remote <code className="font-mono">looper_dev_</code> tokens require TLS termination via a local HTTPS proxy (plaintext remote HTTP is rejected with 403).
        </p>
      </CardHeader>
      <CardContent className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2 rounded-md border border-border p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-sm font-medium">Cloudflare Tunnel</span>
            <Badge variant="default">Recommended</Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Zero VPS needed and does not occupy the iOS VPN slot. Set your tunnel hostname as Public Server URL when pairing.
          </p>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 overflow-x-auto rounded bg-muted px-2.5 py-1.5 font-mono text-xs">
              {cfCmd}
            </code>
            <CopyButton value={cfCmd} what="Cloudflare Tunnel command" />
          </div>
        </div>

        <div className="space-y-2 rounded-md border border-border p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-sm font-medium">Tailscale Serve</span>
            <Badge variant="outline">Private Tailnet</Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Zero-domain WireGuard HTTPS inside your own Tailnet. Pair with your <code className="font-mono">https://&lt;node&gt;.ts.net</code> URL.
          </p>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 overflow-x-auto rounded bg-muted px-2.5 py-1.5 font-mono text-xs">
              {tsCmd}
            </code>
            <CopyButton value={tsCmd} what="Tailscale Serve command" />
          </div>
        </div>
      </CardContent>
    </Card>
  );
}

/** Settings → Mobile Devices: QR pairing, paired devices management, direct APNs push & HTTPS guide. */
export function DevicesSettingsSection() {
  const id = useId();
  const [devicesList, setDevicesList] = useState<MobileDevicesList | null>(null);
  const [pushStatus, setPushStatus] = useState<MobilePushStatus | null>(null);
  const [error, setError] = useState("");
  const [label, setLabel] = useState("");
  const [scope, setScope] = useState<MobileDeviceScope>("full");
  const [publicUrl, setPublicUrl] = useState("");
  const [pairing, setPairing] = useState<MobilePairingPayload | null>(null);
  const pairAction = useAction();

  const load = useCallback(async () => {
    try {
      const [devRes, pushRes] = await Promise.all([fetchMobileDevices(true), fetchMobilePushStatus()]);
      setDevicesList(devRes);
      setPushStatus(pushRes);
      setPublicUrl((prev) => (prev ? prev : devRes.default_server_url));
      setError("");
    } catch (err) {
      setError(errorText(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const generatePairing = async () => {
    await pairAction.run(async () => {
      const created = await createMobilePairingCode({
        label,
        scope,
        public_url: publicUrl,
      });
      setPairing(created);
    });
  };

  const handlePairSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    await generatePairing();
  };

  if (!devicesList || !pushStatus) {
    return error ? (
      <div className="space-y-3">
        <p role="alert" className="break-words text-sm text-destructive">{error}</p>
        <Button variant="outline" onClick={() => void load()}>Retry</Button>
      </div>
    ) : (
      <div className="flex h-32 items-center justify-center">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-label="Loading" />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle className="text-base text-foreground">Pair New Device</CardTitle>
          <p className="text-xs text-muted-foreground">
            Generate a 60-second single-use pairing code and scan the local QR code in the Looper mobile app.
          </p>
        </CardHeader>
        <CardContent className="space-y-4">
          <form onSubmit={handlePairSubmit} className="space-y-3">
            <div className="grid gap-3 md:grid-cols-3">
              <div className="space-y-1">
                <label htmlFor={`${id}-label`} className={LABEL}>Label (optional)</label>
                <Input
                  id={`${id}-label`}
                  value={label}
                  onChange={(e) => setLabel(e.target.value)}
                  placeholder="My iPhone"
                  maxLength={80}
                />
              </div>
              <div className="space-y-1">
                <span className={LABEL}>Access scope</span>
                <div className="flex gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant={scope === "full" ? "default" : "outline"}
                    onClick={() => setScope("full")}
                  >
                    Full access
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant={scope === "read_only" ? "default" : "outline"}
                    onClick={() => setScope("read_only")}
                  >
                    Read-only
                  </Button>
                </div>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-url`} className={LABEL}>Public server URL</label>
                <Input
                  id={`${id}-url`}
                  value={publicUrl}
                  onChange={(e) => setPublicUrl(e.target.value)}
                  placeholder="https://looper.example.com"
                  className="font-mono text-xs"
                />
              </div>
            </div>
            <div className="flex items-center gap-2">
              <Button type="submit" size="sm" disabled={pairAction.busy}>
                {pairAction.busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <QrCode className="h-3.5 w-3.5" />}
                Generate pairing QR
              </Button>
              <Button type="button" size="sm" variant="ghost" onClick={() => void load()}>
                <RefreshCw className="h-3.5 w-3.5" /> Refresh list
              </Button>
            </div>
            {pairAction.error && <p role="alert" className="text-xs text-destructive">{pairAction.error}</p>}
          </form>

          {pairing && (
            <PairingQrCard
              pairing={pairing}
              onClear={() => setPairing(null)}
              onRegenerate={() => void generatePairing()}
              regenerating={pairAction.busy}
            />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base text-foreground">Paired Devices ({devicesList.devices.filter((d) => d.active).length} active)</CardTitle>
          <p className="text-xs text-muted-foreground">
            Each device holds its own revocable <code className="font-mono">looper_dev_</code> bearer token stored in Keychain.
          </p>
        </CardHeader>
        <CardContent>
          {devicesList.devices.length === 0 ? (
            <p className="text-sm text-muted-foreground">No mobile devices paired yet.</p>
          ) : (
            <div className="divide-y divide-border rounded-md border border-border">
              {devicesList.devices.map((device) => (
                <DeviceRow key={device.device_id} device={device} reload={load} />
              ))}
            </div>
          )}
          {error && <p role="alert" className="mt-2 text-xs text-destructive">{error}</p>}
        </CardContent>
      </Card>

      <ApnsPushCard status={pushStatus} onUpdated={setPushStatus} />
      <RemoteAccessGuideCard />
    </div>
  );
}
