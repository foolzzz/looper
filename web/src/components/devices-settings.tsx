import { useCallback, useEffect, useId, useMemo, useState } from "react";
import {
  Bell,
  Check,
  Copy,
  ExternalLink,
  Globe,
  Loader2,
  QrCode,
  Radio,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Smartphone,
  Trash2,
  Usb,
  Wifi,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { LABEL, Row } from "@/components/registry-ui";
import {
  configureMobilePush,
  configureRemoteAccessDirect,
  configureRemoteAccessRelay,
  createIosUdidWatch,
  createMobilePairingCode,
  detectUsbIosDevices,
  fetchMobileDevices,
  fetchMobilePushStatus,
  fetchRemoteAccessStatus,
  joinRemoteAccessRelay,
  pollIosUdidWatch,
  revokeMobileDevice,
  testMobilePush,
  updateMobileDevice,
  type IosUdidCaptured,
  type IosUdidWatchCreate,
  type IosUsbDetectResult,
  type MobileDevice,
  type MobileDeviceScope,
  type MobileDevicesList,
  type MobilePairingMode,
  type MobilePairingPayload,
  type MobilePushEnvironment,
  type MobilePushEventKey,
  type MobilePushStatus,
  type MobilePushTestResult,
  type RemoteAccessEndpointKind,
  type RemoteAccessRelayState,
  type RemoteAccessStatus,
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

function isLoopbackHost(host: string): boolean {
  const clean = host.trim().toLowerCase().replace(/^\[|\]$/g, "");
  return clean === "localhost" || clean === "::1" || clean === "127.0.0.1" || /^127\.\d+\.\d+\.\d+$/.test(clean);
}

function isLoopbackUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    return isLoopbackHost(parsed.hostname);
  } catch {
    return false;
  }
}

function endpointKindLabel(kind: RemoteAccessEndpointKind, url?: string): string {
  if (url && isLoopbackUrl(url)) return "Local Simulator Only · 仅本机回环";
  if (kind === "direct_lan") return "LAN Direct";
  if (kind === "direct_public") return "Direct HTTPS";
  return "Relay";
}

function relayStateBadge(state: RemoteAccessRelayState): {
  label: string;
  variant: "default" | "success" | "warning" | "destructive" | "outline";
} {
  switch (state) {
    case "connected":
      return { label: "Connected", variant: "success" };
    case "connecting":
      return { label: "Connecting", variant: "warning" };
    case "reconnecting":
      return { label: "Reconnecting", variant: "warning" };
    case "auth_failed":
      return { label: "Auth Failed", variant: "destructive" };
    case "stopped":
      return { label: "Stopped", variant: "outline" };
    default:
      return { label: "Disabled", variant: "outline" };
  }
}

function tlsModeLabel(mode: RemoteAccessStatus["direct"]["tls_mode"]): string {
  if (mode === "self_signed") return "Native TLS (Self-signed)";
  if (mode === "custom") return "Native TLS (Custom)";
  return "Plain HTTP";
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
  const loopbackOnly = Boolean(pairing.loopback_only) || isLoopbackUrl(pairing.server_url);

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

      {loopbackOnly && (
        <div
          role="alert"
          data-testid="pairing-loopback-warning"
          className="flex items-start gap-2 rounded-md border border-amber-500/50 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-200"
        >
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
          <div className="space-y-1">
            <p className="font-medium">
              Local Simulator Only (127.0.0.1) — a physical iPhone cannot reach this loopback address.
            </p>
            <p>
              Enter a reachable Tunnel / HTTPS URL in <strong className="font-medium">Server URL override</strong>{" "}
              (for example Cloudflare Tunnel or Tailscale Serve), or restart Looper bound to LAN with{" "}
              <code className="font-mono">--host 0.0.0.0 --tls-self-signed</code>.
            </p>
          </div>
        </div>
      )}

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
            Primary server: <code className="font-mono">{pairing.server_url}</code> ({pairing.server_name}).
            Single-use; expires automatically after {pairing.ttl_seconds}s.
          </p>

          {pairing.endpoints && pairing.endpoints.length > 0 && (
            <div className="space-y-1.5" data-testid="pairing-endpoints-list">
              <span className={LABEL}>Embedded endpoints ({pairing.endpoints.length})</span>
              <ul className="space-y-1">
                {pairing.endpoints.map((ep, idx) => {
                  const epLoopback = isLoopbackUrl(ep.url);
                  return (
                    <li
                      key={`${ep.kind}-${ep.url}`}
                      className="flex flex-wrap items-center gap-2 rounded border border-border bg-muted/30 px-2.5 py-1.5 text-xs"
                    >
                      <Badge variant={idx === 0 ? "default" : "outline"}>
                        {idx === 0 ? "Primary" : `Fallback ${idx}`}
                      </Badge>
                      <Badge variant={epLoopback ? "warning" : "outline"}>{endpointKindLabel(ep.kind, ep.url)}</Badge>
                      {ep.tls_pinned && <Badge variant="success">TLS Pinned</Badge>}
                      <code className="min-w-0 break-all font-mono text-[11px]">{ep.url}</code>
                    </li>
                  );
                })}
              </ul>
              {pairing.cert_sha256 && (
                <p className="text-[11px] text-muted-foreground">
                  Pinned cert SHA-256: <code className="font-mono">{pairing.cert_sha256.slice(0, 16)}…</code>
                </p>
              )}
            </div>
          )}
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

function RemoteAccessCard({
  status,
  onUpdated,
  onRefresh,
}: {
  status: RemoteAccessStatus;
  onUpdated: (next: RemoteAccessStatus) => void;
  onRefresh: () => Promise<void>;
}) {
  const id = useId();
  const [allowPrivateLanHttp, setAllowPrivateLanHttp] = useState(status.direct.allow_private_lan_http);
  const [directPublicUrl, setDirectPublicUrl] = useState(status.direct.public_url);
  const [bonjourEnabled, setBonjourEnabled] = useState(status.direct.bonjour_enabled);
  const [directNotice, setDirectNotice] = useState("");
  const directAction = useAction();

  const [relayTab, setRelayTab] = useState<"join" | "manual">("join");
  const [joinRelayUrl, setJoinRelayUrl] = useState(status.relay.url);
  const [joinSlug, setJoinSlug] = useState(status.relay.slug);
  const [joinSecret, setJoinSecret] = useState("");
  const [manualRelayUrl, setManualRelayUrl] = useState(status.relay.url);
  const [manualSlug, setManualSlug] = useState(status.relay.slug);
  const [manualToken, setManualToken] = useState("");
  const [manualPublicUrl, setManualPublicUrl] = useState(status.relay.public_url);
  const [relayNotice, setRelayNotice] = useState("");
  const relayAction = useAction();

  useEffect(() => {
    setAllowPrivateLanHttp(status.direct.allow_private_lan_http);
    setDirectPublicUrl(status.direct.public_url);
    setBonjourEnabled(status.direct.bonjour_enabled);
  }, [status.direct.allow_private_lan_http, status.direct.public_url, status.direct.bonjour_enabled]);

  useEffect(() => {
    if (status.relay.url) {
      setJoinRelayUrl((prev) => prev || status.relay.url);
      setManualRelayUrl((prev) => prev || status.relay.url);
    }
    if (status.relay.slug) {
      setJoinSlug((prev) => prev || status.relay.slug);
      setManualSlug((prev) => prev || status.relay.slug);
    }
    if (status.relay.public_url) {
      setManualPublicUrl((prev) => prev || status.relay.public_url);
    }
  }, [status.relay.url, status.relay.slug, status.relay.public_url]);

  const saveDirect = async (e: React.FormEvent) => {
    e.preventDefault();
    setDirectNotice("");
    const ok = await directAction.run(async () => {
      const updated = await configureRemoteAccessDirect({
        allow_private_lan_http: allowPrivateLanHttp,
        public_url: directPublicUrl.trim(),
        bonjour_enabled: bonjourEnabled,
      });
      onUpdated(updated);
      setDirectNotice("Direct access settings saved.");
    });
    if (!ok) setDirectNotice("");
  };

  const handleRelayJoin = async (e: React.FormEvent) => {
    e.preventDefault();
    setRelayNotice("");
    const ok = await relayAction.run(async () => {
      const updated = await joinRemoteAccessRelay({
        relay_url: joinRelayUrl.trim(),
        slug: joinSlug.trim(),
        join_secret: joinSecret.trim(),
      });
      onUpdated(updated);
      setJoinSecret("");
      setRelayNotice("Joined Relay node and started outbound tunnel.");
    });
    if (!ok) setRelayNotice("");
  };

  const handleManualRelaySave = async (e: React.FormEvent) => {
    e.preventDefault();
    setRelayNotice("");
    const ok = await relayAction.run(async () => {
      const payload: { enabled: boolean; url: string; slug: string; token?: string; public_url?: string } = {
        enabled: true,
        url: manualRelayUrl.trim(),
        slug: manualSlug.trim(),
      };
      if (manualToken.trim()) payload.token = manualToken.trim();
      if (manualPublicUrl.trim()) payload.public_url = manualPublicUrl.trim();
      const updated = await configureRemoteAccessRelay(payload);
      onUpdated(updated);
      setManualToken("");
      setRelayNotice("Relay configuration saved and connecting.");
    });
    if (!ok) setRelayNotice("");
  };

  const handleDisableRelay = async () => {
    setRelayNotice("");
    const ok = await relayAction.run(async () => {
      const updated = await configureRemoteAccessRelay({ enabled: false });
      onUpdated(updated);
      setRelayNotice("Optional Relay disabled.");
    });
    if (!ok) setRelayNotice("");
  };

  const relayBadge = relayStateBadge(status.relay.state);
  const directLoopbackOnly = status.direct.loopback_only ?? isLoopbackHost(status.direct.listen_host);
  const bonjourPausedForLoopback =
    status.direct.bonjour_enabled && !status.direct.bonjour_active && directLoopbackOnly;

  return (
    <Card data-testid="remote-access-card">
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-2 text-base text-foreground">
              <Globe className="h-4 w-4 text-primary" />
              Remote Access (Direct-First & Optional Relay)
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              Direct LAN or public HTTPS works with zero Relay server. Enable an optional self-hosted Relay only when you need NAT traversal over cellular networks.
            </p>
          </div>
          <Button type="button" size="sm" variant="ghost" onClick={() => void onRefresh()}>
            <RefreshCw className="h-3.5 w-3.5" /> Refresh
          </Button>
        </div>
      </CardHeader>
      <CardContent className="grid gap-6 lg:grid-cols-2">
        {/* Direct Access (First-class) */}
        <div className="space-y-4 rounded-md border border-border p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Wifi className="h-4 w-4 text-primary" />
              <span className="text-sm font-medium">Direct Access</span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              <Badge variant={status.direct.tls_mode === "off" ? "outline" : "success"}>
                {status.direct.tls_mode !== "off" && <ShieldCheck className="mr-1 h-3 w-3" />}
                {tlsModeLabel(status.direct.tls_mode)}
              </Badge>
              {status.direct.bonjour_active && (
                <Badge variant="default">
                  <Radio className="mr-1 h-3 w-3" /> Bonjour active
                </Badge>
              )}
            </div>
          </div>

          <div className="space-y-2 rounded-md border border-border bg-muted/30 p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-muted-foreground">Listener</span>
              <code className="font-mono text-foreground">
                {status.direct.listen_host}:{status.direct.listen_port}
              </code>
            </div>
            {status.direct.cert_sha256 && (
              <div className="space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-muted-foreground">TLS SHA-256 fingerprint</span>
                  <CopyButton value={status.direct.cert_sha256} what="TLS certificate fingerprint" />
                </div>
                <code
                  className="block break-all rounded bg-background px-2 py-1 font-mono text-[11px]"
                  data-testid="direct-cert-fp"
                >
                  {status.direct.cert_sha256}
                </code>
              </div>
            )}
            {status.direct.advertised_urls.length > 0 && (
              <div className="space-y-1">
                <span className="text-muted-foreground">Advertised URLs</span>
                <div className="flex flex-wrap gap-1.5">
                  {status.direct.advertised_urls.map((url) => (
                    <code key={url} className="rounded bg-background px-2 py-0.5 font-mono text-[11px]">
                      {url}
                    </code>
                  ))}
                </div>
              </div>
            )}
          </div>

          <form onSubmit={saveDirect} className="space-y-3">
            <div className="flex items-center justify-between gap-3 rounded-md border border-border px-3 py-2">
              <div className="min-w-0">
                <p className="text-xs font-medium">Allow Private LAN HTTP</p>
                <p className="text-[11px] text-muted-foreground">
                  Only RFC1918 / CGNAT / IPv6 ULA peers without proxy headers. Public plaintext HTTP is always rejected (403).
                </p>
              </div>
              <Switch
                checked={allowPrivateLanHttp}
                onChange={setAllowPrivateLanHttp}
                label="Allow Private LAN HTTP"
              />
            </div>

            <div className="flex items-center justify-between gap-3 rounded-md border border-border px-3 py-2">
              <div className="min-w-0">
                <p className="text-xs font-medium">Bonjour LAN discovery (_looper._tcp)</p>
                <p className="text-[11px] text-muted-foreground">
                  Broadcast scheme, version, port, host, and TLS fingerprint on the local Wi-Fi (non-loopback bind required).
                </p>
              </div>
              <Switch
                checked={bonjourEnabled}
                onChange={setBonjourEnabled}
                label="Bonjour LAN discovery"
              />
            </div>

            {bonjourPausedForLoopback && (
              <p
                role="alert"
                data-testid="bonjour-loopback-warning"
                className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-200"
              >
                Bonjour LAN discovery is paused while Looper listens only on{" "}
                <code className="font-mono">{status.direct.listen_host}</code>. Bind to LAN (for example{" "}
                <code className="font-mono">--host 0.0.0.0 --tls-self-signed</code>) to advertise on Wi-Fi.
              </p>
            )}

            <div className="space-y-1">
              <label htmlFor={`${id}-direct-public-url`} className={LABEL}>
                Custom public direct URL (optional)
              </label>
              <Input
                id={`${id}-direct-public-url`}
                value={directPublicUrl}
                onChange={(e) => setDirectPublicUrl(e.target.value)}
                placeholder="https://looper.example.com"
                className="font-mono text-xs"
              />
            </div>

            <div className="flex items-center gap-2">
              <Button type="submit" size="sm" disabled={directAction.busy}>
                {directAction.busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                Save direct settings
              </Button>
            </div>
            {directNotice && <p className="text-xs text-muted-foreground">{directNotice}</p>}
            {directAction.error && <p role="alert" className="text-xs text-destructive">{directAction.error}</p>}
          </form>
        </div>

        {/* Optional Relay */}
        <div className="space-y-4 rounded-md border border-border p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Globe className="h-4 w-4 text-muted-foreground" />
              <span className="text-sm font-medium">Optional Relay Tunnel</span>
            </div>
            <div className="flex items-center gap-2">
              <Badge variant={relayBadge.variant} data-testid="relay-state-badge">
                {relayBadge.label}
              </Badge>
              {status.relay.enabled && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => void handleDisableRelay()}
                  disabled={relayAction.busy}
                >
                  Disable Relay
                </Button>
              )}
            </div>
          </div>

          {status.relay.public_url && (
            <div className="space-y-1.5 rounded-md border border-border bg-muted/30 p-3 text-xs">
              <div className="flex items-center justify-between gap-2">
                <span className="text-muted-foreground">Relay public URL</span>
                <CopyButton value={status.relay.public_url} what="Relay public URL" />
              </div>
              <code className="block break-all rounded bg-background px-2 py-1 font-mono text-[11px]" data-testid="relay-public-url">
                {status.relay.public_url}
              </code>
              {status.relay.enabled && (
                <p className="text-[11px] text-muted-foreground">
                  Slug <code className="font-mono">{status.relay.slug}</code>
                  {" · "}streams: {status.relay.active_streams}
                  {" · "}reconnects: {status.relay.reconnect_count}
                  {status.relay.connected_since ? ` · since ${formatTimestamp(status.relay.connected_since)}` : ""}
                </p>
              )}
            </div>
          )}

          {status.relay.last_error && (
            <p role="alert" className="text-xs text-destructive">
              Relay status detail: {status.relay.last_error}
            </p>
          )}

          <div className="flex gap-2">
            <Button
              type="button"
              size="sm"
              variant={relayTab === "join" ? "default" : "outline"}
              onClick={() => setRelayTab("join")}
            >
              Join Relay
            </Button>
            <Button
              type="button"
              size="sm"
              variant={relayTab === "manual" ? "default" : "outline"}
              onClick={() => setRelayTab("manual")}
            >
              Manual config
            </Button>
          </div>

          {relayTab === "join" ? (
            <form onSubmit={handleRelayJoin} className="space-y-3" data-testid="relay-join-form">
              <p className="text-xs text-muted-foreground">
                One-step enrollment against a self-hosted <code className="font-mono">looper relay serve</code> node. Saves the issued token with mode <code className="font-mono">0600</code> and opens the tunnel immediately.
              </p>
              <div className="space-y-1">
                <label htmlFor={`${id}-join-url`} className={LABEL}>Relay URL</label>
                <Input
                  id={`${id}-join-url`}
                  value={joinRelayUrl}
                  onChange={(e) => setJoinRelayUrl(e.target.value)}
                  placeholder="wss://relay.example.com/v1/tunnel"
                  className="font-mono text-xs"
                  required
                />
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <label htmlFor={`${id}-join-slug`} className={LABEL}>Instance slug</label>
                  <Input
                    id={`${id}-join-slug`}
                    value={joinSlug}
                    onChange={(e) => setJoinSlug(e.target.value)}
                    placeholder="alice-mac"
                    className="font-mono text-xs"
                    required
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-join-secret`} className={LABEL}>Join secret</label>
                  <Input
                    id={`${id}-join-secret`}
                    type="password"
                    value={joinSecret}
                    onChange={(e) => setJoinSecret(e.target.value)}
                    placeholder="looper_join_..."
                    className="font-mono text-xs"
                    autoComplete="off"
                    required
                  />
                </div>
              </div>
              <Button type="submit" size="sm" disabled={relayAction.busy}>
                {relayAction.busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                Join Relay
              </Button>
            </form>
          ) : (
            <form onSubmit={handleManualRelaySave} className="space-y-3" data-testid="relay-manual-form">
              <div className="space-y-1">
                <label htmlFor={`${id}-manual-url`} className={LABEL}>Relay tunnel URL</label>
                <Input
                  id={`${id}-manual-url`}
                  value={manualRelayUrl}
                  onChange={(e) => setManualRelayUrl(e.target.value)}
                  placeholder="wss://relay.example.com/v1/tunnel"
                  className="font-mono text-xs"
                  required
                />
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <label htmlFor={`${id}-manual-slug`} className={LABEL}>Instance slug</label>
                  <Input
                    id={`${id}-manual-slug`}
                    value={manualSlug}
                    onChange={(e) => setManualSlug(e.target.value)}
                    placeholder="alice-mac"
                    className="font-mono text-xs"
                    required
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-manual-token`} className={LABEL}>
                    Relay token {status.relay.has_token ? "(leave blank to keep saved)" : ""}
                  </label>
                  <Input
                    id={`${id}-manual-token`}
                    type="password"
                    value={manualToken}
                    onChange={(e) => setManualToken(e.target.value)}
                    placeholder="looper_rly_..."
                    className="font-mono text-xs"
                    autoComplete="off"
                  />
                </div>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-manual-pub`} className={LABEL}>Public URL (optional)</label>
                <Input
                  id={`${id}-manual-pub`}
                  value={manualPublicUrl}
                  onChange={(e) => setManualPublicUrl(e.target.value)}
                  placeholder="https://alice-mac.example.com"
                  className="font-mono text-xs"
                />
              </div>
              <Button type="submit" size="sm" disabled={relayAction.busy}>
                {relayAction.busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                Save & Connect Relay
              </Button>
            </form>
          )}

          {relayNotice && <p className="text-xs text-muted-foreground">{relayNotice}</p>}
          {relayAction.error && <p role="alert" className="text-xs text-destructive">{relayAction.error}</p>}
        </div>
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

function IosUdidHelperCard({
  autoPrimaryPlaceholder,
}: {
  autoPrimaryPlaceholder: string;
}) {
  const id = useId();
  const [urlOverride, setUrlOverride] = useState("");
  const [watch, setWatch] = useState<IosUdidWatchCreate | null>(null);
  const [selectedBaseUrl, setSelectedBaseUrl] = useState<string | null>(null);
  const [captured, setCaptured] = useState<IosUdidCaptured | null>(null);
  const [usbResult, setUsbResult] = useState<IosUsbDetectResult | null>(null);
  const qrAction = useAction();
  const usbAction = useAction();

  const activeBaseUrl = selectedBaseUrl || watch?.base_url || "";
  const activeHelpUrl = useMemo(() => {
    if (!watch) return "";
    if (!selectedBaseUrl) return watch.help_url;
    const cleanBase = selectedBaseUrl.replace(/\/+$/, "");
    return `${cleanBase}/ios/udid?watch=${encodeURIComponent(watch.watch_id)}`;
  }, [watch, selectedBaseUrl]);
  const activeIsHttps = selectedBaseUrl ? selectedBaseUrl.startsWith("https://") : Boolean(watch?.is_https);
  const activeLoopbackOnly = selectedBaseUrl ? isLoopbackUrl(selectedBaseUrl) : Boolean(watch?.loopback_only);
  const nonLoopbackEndpoints = useMemo(() => {
    if (!watch?.endpoints) return [];
    const seen = new Set<string>();
    return watch.endpoints.filter((ep) => {
      const clean = ep.url.replace(/\/+$/, "");
      if (!clean || seen.has(clean) || isLoopbackUrl(clean)) return false;
      seen.add(clean);
      return true;
    });
  }, [watch]);

  const qrMatrix = useMemo(() => {
    if (!activeHelpUrl) return null;
    try {
      return encodeQrMatrix(activeHelpUrl);
    } catch {
      return null;
    }
  }, [activeHelpUrl]);

  useEffect(() => {
    if (!watch || captured) return;
    let cancelled = false;
    const timer = window.setInterval(async () => {
      try {
        const res = await pollIosUdidWatch(watch.watch_id);
        if (cancelled) return;
        if (res.captured) {
          setCaptured(res.captured);
        } else if (!res.active) {
          setWatch(null);
        }
      } catch {
        // Ignore transient poll errors while waiting for the iPhone callback.
      }
    }, 2500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [watch, captured]);

  const startQrWatch = async () => {
    await qrAction.run(async () => {
      setCaptured(null);
      setSelectedBaseUrl(null);
      const created = await createIosUdidWatch({
        public_url: urlOverride.trim() ? urlOverride.trim() : undefined,
      });
      setWatch(created);
    });
  };

  const runUsbDetect = async () => {
    await usbAction.run(async () => {
      const detected = await detectUsbIosDevices();
      setUsbResult(detected);
    });
  };

  return (
    <Card data-testid="ios-udid-helper-card">
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-2">
        <div className="space-y-1">
          <CardTitle className="text-base text-foreground">
            iOS 设备 UDID 获取助手 · iOS UDID Helper
          </CardTitle>
          <p className="text-xs text-muted-foreground">
            便于 iPhone / iPad 在 Safari 访问 <code className="font-mono">/ios/udid</code> 通过临时描述文件一键读取 UDID，或直接检测本机 USB 连接的 iOS 设备（用于 Apple Developer 注册测试真机）。
          </p>
        </div>
        <a
          href="/ios/udid"
          target="_blank"
          rel="noreferrer"
          className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md border border-border bg-background px-2.5 text-xs font-medium text-foreground transition-colors hover:bg-muted"
        >
          <ExternalLink className="h-3.5 w-3.5" /> 打开帮助页 (/ios/udid)
        </a>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid gap-3 md:grid-cols-[1fr_auto] md:items-end">
          <div className="space-y-1">
            <label htmlFor={`${id}-udid-url`} className={LABEL}>
              手机访问地址覆盖（可选 · 推荐 HTTPS / 局域网 IP）
            </label>
            <Input
              id={`${id}-udid-url`}
              value={urlOverride}
              onChange={(e) => setUrlOverride(e.target.value)}
              placeholder={`自动推导: ${autoPrimaryPlaceholder}`}
              className="font-mono text-xs"
            />
          </div>
          <div className="flex flex-wrap gap-2">
            <Button type="button" size="sm" onClick={() => void startQrWatch()} disabled={qrAction.busy}>
              {qrAction.busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <QrCode className="h-3.5 w-3.5" />}
              生成扫码获取二维码
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void runUsbDetect()}
              disabled={usbAction.busy}
            >
              {usbAction.busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Usb className="h-3.5 w-3.5" />}
              检测本机 USB 设备
            </Button>
          </div>
        </div>

        {qrAction.error && <p role="alert" className="text-xs text-destructive">{qrAction.error}</p>}
        {usbAction.error && <p role="alert" className="text-xs text-destructive">{usbAction.error}</p>}

        {watch && (
          <div className="rounded-lg border border-border bg-muted/20 p-4" data-testid="ios-udid-qr-panel">
            <div className="flex flex-col gap-4 sm:flex-row sm:items-start">
              {qrMatrix && (
                <div className="shrink-0 rounded-md border border-border bg-white p-2.5">
                  <svg
                    role="img"
                    aria-label="iOS UDID help page QR code"
                    viewBox={`0 0 ${qrMatrix.size + 8} ${qrMatrix.size + 8}`}
                    className="h-36 w-36"
                    shapeRendering="crispEdges"
                  >
                    <rect width="100%" height="100%" fill="#ffffff" />
                    {qrMatrix.modules.map((row, y) =>
                      row.map((dark, x) =>
                        dark ? <rect key={`${x}-${y}`} x={x + 4} y={y + 4} width={1} height={1} fill="#000000" /> : null,
                      ),
                    )}
                  </svg>
                </div>
              )}
              <div className="min-w-0 flex-1 space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={captured ? "success" : "outline"}>
                    {captured ? "已捕获设备 UDID" : "等待 iPhone Safari 扫码获取…"}
                  </Badge>
                  {activeIsHttps ? (
                    <Badge variant="success">HTTPS</Badge>
                  ) : (
                    <Badge variant="warning">HTTP</Badge>
                  )}
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      setWatch(null);
                      setSelectedBaseUrl(null);
                    }}
                  >
                    关闭
                  </Button>
                </div>

                {nonLoopbackEndpoints.length > 1 && (
                  <div className="space-y-1" data-testid="ios-udid-endpoint-pills">
                    <span className={LABEL}>切换扫码地址（点击切换二维码）</span>
                    <div className="flex flex-wrap gap-1.5">
                      {nonLoopbackEndpoints.map((ep) => {
                        const clean = ep.url.replace(/\/+$/, "");
                        const isSelected = activeBaseUrl.replace(/\/+$/, "") === clean;
                        return (
                          <Button
                            key={clean}
                            type="button"
                            size="sm"
                            variant={isSelected ? "default" : "outline"}
                            aria-pressed={isSelected}
                            onClick={() => setSelectedBaseUrl(clean)}
                            className="h-7 px-2 font-mono text-[11px]"
                          >
                            {clean}
                          </Button>
                        );
                      })}
                    </div>
                  </div>
                )}

                {activeLoopbackOnly && (
                  <p role="alert" className="rounded border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-700 dark:text-amber-300">
                    当前服务仅监听本机回环地址（127.0.0.1），手机无法直接扫码访问。请在上方开启 LAN / Relay 远程访问，或在上方输入框填入可访问的 HTTPS 隧道地址；也可直接用数据线点击「检测本机 USB 设备」。
                  </p>
                )}

                <div className="flex flex-wrap items-center gap-2">
                  <code className="min-w-0 flex-1 break-all rounded border border-border bg-background px-2 py-1 font-mono text-[11px]">
                    {activeHelpUrl}
                  </code>
                  <CopyButton value={activeHelpUrl} what="UDID help URL" />
                </div>

                <p className="text-[11px] text-muted-foreground">
                  用 iPhone 系统相机扫码并在 Safari 中打开 → 点「一键获取本机 UDID」→ 在设置中安装临时描述文件后，UDID 会同时展示在手机并自动同步回此处（有效期 15 分钟）。
                </p>
              </div>
            </div>
          </div>
        )}

        {captured && (
          <div
            className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3.5 space-y-2"
            data-testid="ios-udid-captured-result"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <Badge variant="success">已获取 UDID</Badge>
                {captured.product && <Badge variant="outline">{captured.product}</Badge>}
                {captured.version && <Badge variant="outline">iOS {captured.version}</Badge>}
                {captured.device_name && <span className="text-xs font-medium">{captured.device_name}</span>}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <CopyButton value={captured.udid} what="iOS UDID" />
                <CopyButton
                  value={`${captured.device_name || captured.product || "iPhone"}\t${captured.udid}`}
                  what="Apple Developer device line"
                />
              </div>
            </div>
            <code className="block break-all rounded border border-emerald-500/30 bg-background px-2.5 py-1.5 font-mono text-xs font-semibold">
              {captured.udid}
            </code>
          </div>
        )}

        {usbResult && (
          <div className="space-y-2" data-testid="ios-usb-detect-result">
            {!usbResult.supported ? (
              <p className="text-xs text-muted-foreground">
                当前服务器运行在非 macOS 平台，USB 自动检测不可用，请使用上方二维码或 iPhone 访问 <code className="font-mono">/ios/udid</code>。
              </p>
            ) : usbResult.devices.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                未检测到 USB 连接的 iOS 设备。请用数据线连接 iPhone / iPad，解锁手机并在弹窗中点击「信任此电脑」后重试。
              </p>
            ) : (
              <div className="divide-y divide-border rounded-md border border-border">
                {usbResult.devices.map((dev) => (
                  <div key={dev.udid} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex flex-wrap items-center gap-2 text-xs font-medium">
                        <Smartphone className="h-3.5 w-3.5 text-muted-foreground" />
                        <span>{dev.name}</span>
                        {dev.os_version && <Badge variant="outline">iOS {dev.os_version}</Badge>}
                        <Badge variant="outline">{dev.source}</Badge>
                      </div>
                      <code className="block break-all font-mono text-xs text-muted-foreground">{dev.udid}</code>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <CopyButton value={dev.udid} what={`${dev.name} UDID`} />
                      <CopyButton value={`${dev.name}\t${dev.udid}`} what={`${dev.name} Apple Portal line`} />
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

/** Settings → Mobile Devices: Remote Access (direct & optional Relay), QR pairing, paired devices & direct APNs push. */
export function DevicesSettingsSection() {
  const id = useId();
  const [devicesList, setDevicesList] = useState<MobileDevicesList | null>(null);
  const [pushStatus, setPushStatus] = useState<MobilePushStatus | null>(null);
  const [remoteAccess, setRemoteAccess] = useState<RemoteAccessStatus | null>(null);
  const [error, setError] = useState("");
  const [label, setLabel] = useState("");
  const [scope, setScope] = useState<MobileDeviceScope>("full");
  const [pairMode, setPairMode] = useState<MobilePairingMode>("both");
  const [publicUrl, setPublicUrl] = useState("");
  const [pairing, setPairing] = useState<MobilePairingPayload | null>(null);
  const pairAction = useAction();

  const load = useCallback(async () => {
    try {
      const [devRes, pushRes, raRes] = await Promise.all([
        fetchMobileDevices(true),
        fetchMobilePushStatus(),
        fetchRemoteAccessStatus(),
      ]);
      setDevicesList(devRes);
      setPushStatus(pushRes);
      setRemoteAccess(raRes);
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
        mode: pairMode,
        public_url: publicUrl.trim() ? publicUrl.trim() : undefined,
      });
      setPairing(created);
    });
  };

  const handlePairSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    await generatePairing();
  };

  if (!devicesList || !pushStatus || !remoteAccess) {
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

  const relayAvailable = remoteAccess.relay.enabled && Boolean(remoteAccess.relay.public_url);
  const autoPrimaryPlaceholder =
    remoteAccess.recommended_endpoints[0]?.url || devicesList.default_server_url || "https://looper.example.com";

  return (
    <div className="space-y-6">
      <RemoteAccessCard status={remoteAccess} onUpdated={setRemoteAccess} onRefresh={load} />
      <IosUdidHelperCard autoPrimaryPlaceholder={autoPrimaryPlaceholder} />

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
                <label htmlFor={`${id}-url`} className={LABEL}>Server URL override (optional)</label>
                <Input
                  id={`${id}-url`}
                  value={publicUrl}
                  onChange={(e) => setPublicUrl(e.target.value)}
                  placeholder={`Auto: ${autoPrimaryPlaceholder}`}
                  className="font-mono text-xs"
                />
              </div>
            </div>

            <div className="space-y-1">
              <span className={LABEL}>QR endpoint mode</span>
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant={pairMode === "both" ? "default" : "outline"}
                  onClick={() => setPairMode("both")}
                >
                  Both (Direct-First)
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={pairMode === "direct" ? "default" : "outline"}
                  onClick={() => setPairMode("direct")}
                >
                  Direct Only
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={pairMode === "relay" ? "default" : "outline"}
                  onClick={() => setPairMode("relay")}
                  disabled={!relayAvailable}
                  title={relayAvailable ? "Embed only the Relay endpoint" : "Enable and connect Relay first"}
                >
                  Relay Only
                </Button>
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
