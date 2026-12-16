// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DevicesSettingsSection } from "@/components/devices-settings";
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
  type MobileDevice,
  type MobilePushStatus,
  type RemoteAccessStatus,
} from "@/lib/api";
import { encodeQrMatrix } from "@/lib/qr-svg";
import { SETTINGS_PAGES, isSettingsPage } from "@/lib/settings-pages";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchMobileDevices: vi.fn(),
  createMobilePairingCode: vi.fn(),
  updateMobileDevice: vi.fn(),
  revokeMobileDevice: vi.fn(),
  fetchMobilePushStatus: vi.fn(),
  configureMobilePush: vi.fn(),
  testMobilePush: vi.fn(),
  fetchRemoteAccessStatus: vi.fn(),
  configureRemoteAccessDirect: vi.fn(),
  configureRemoteAccessRelay: vi.fn(),
  joinRemoteAccessRelay: vi.fn(),
  createIosUdidWatch: vi.fn(),
  pollIosUdidWatch: vi.fn(),
  detectUsbIosDevices: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SAMPLE_DEVICE: MobileDevice = {
  device_id: "dev-aabbccddeeff",
  name: "iPhone 16 Pro",
  platform: "ios",
  os_version: "18.3",
  app_version: "0.1.0",
  scope: "full",
  token_prefix: "looper_dev_abc",
  push_provider: "apns",
  has_push_token: true,
  live_activity_count: 1,
  last_seen_at: "2026-12-12T08:00:00Z",
  last_ip_hint: "198.51.100.10",
  created_at: "2026-12-12T07:00:00Z",
  revoked_at: null,
  active: true,
};

const SAMPLE_PUSH: MobilePushStatus = {
  enabled: false,
  configured: false,
  team_id: "",
  key_id: "",
  bundle_id: "",
  p8_key_path: "",
  p8_key_valid: false,
  p8_key_error: "",
  h2_available: true,
  environment: "production",
  events: {
    gate_opened: true,
    client_confirm: true,
    cost_hold: true,
    task_completed: true,
    oncall_alert: true,
  },
  cooldown_seconds: 300,
  stats_24h: { sent: 4, failed: 1, skipped: 2 },
  active_push_devices: 1,
};

const SAMPLE_REMOTE_ACCESS: RemoteAccessStatus = {
  direct: {
    listen_host: "0.0.0.0",
    listen_port: 8767,
    tls_mode: "self_signed",
    cert_sha256: "a".repeat(64),
    allow_private_lan_http: false,
    public_url: "",
    bonjour_enabled: true,
    bonjour_active: true,
    loopback_only: false,
    advertised_urls: ["https://192.168.1.50:8767"],
  },
  relay: {
    enabled: true,
    state: "connected",
    url: "wss://relay.example.test/v1/tunnel",
    slug: "alice-mac",
    public_url: "https://alice-mac.example.test",
    has_token: true,
    connected_since: "2026-12-14T08:00:00Z",
    active_streams: 2,
    reconnect_count: 0,
    last_error: null,
  },
  recommended_endpoints: [
    { url: "https://192.168.1.50:8767", kind: "direct_lan", tls_pinned: true },
    { url: "https://alice-mac.example.test", kind: "relay", tls_pinned: false },
  ],
};

let root: Root;
let host: HTMLElement;

async function render() {
  await act(async () => {
    root.render(<DevicesSettingsSection />);
  });
}

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(() => {
  vi.mocked(fetchMobileDevices).mockResolvedValue({
    devices: [SAMPLE_DEVICE],
    default_server_url: "https://looper.example.test",
  });
  vi.mocked(fetchMobilePushStatus).mockResolvedValue(SAMPLE_PUSH);
  vi.mocked(fetchRemoteAccessStatus).mockResolvedValue(SAMPLE_REMOTE_ACCESS);
  vi.mocked(configureRemoteAccessDirect).mockResolvedValue({
    ...SAMPLE_REMOTE_ACCESS,
    direct: {
      ...SAMPLE_REMOTE_ACCESS.direct,
      allow_private_lan_http: true,
    },
  });
  vi.mocked(configureRemoteAccessRelay).mockResolvedValue({
    ...SAMPLE_REMOTE_ACCESS,
    relay: {
      ...SAMPLE_REMOTE_ACCESS.relay,
      enabled: false,
      state: "disabled",
    },
  });
  vi.mocked(joinRemoteAccessRelay).mockResolvedValue(SAMPLE_REMOTE_ACCESS);
  vi.mocked(createMobilePairingCode).mockResolvedValue({
    code: "pair-secret-code-1234",
    pairing_uri:
      "looper://pair?url=https%3A%2F%2F192.168.1.50%3A8767&code=pair-secret-code-1234&name=alice-mac&alt=https%3A%2F%2Falice-mac.example.test&fp=" +
      "a".repeat(64),
    server_url: "https://192.168.1.50:8767",
    server_name: "alice-mac",
    scope: "full",
    label: "Work iPhone",
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    ttl_seconds: 60,
    endpoints: SAMPLE_REMOTE_ACCESS.recommended_endpoints,
    cert_sha256: "a".repeat(64),
    loopback_only: false,
  });
  vi.mocked(updateMobileDevice).mockResolvedValue({ ...SAMPLE_DEVICE, scope: "read_only" });
  vi.mocked(revokeMobileDevice).mockResolvedValue({ revoked: SAMPLE_DEVICE.device_id, closed_streams: 1 });
  vi.mocked(configureMobilePush).mockResolvedValue({ ...SAMPLE_PUSH, team_id: "TEAM123456" });
  vi.mocked(testMobilePush).mockResolvedValue({
    dry_run: true,
    attempted: 1,
    sent: 0,
    failed: 0,
    skipped: 1,
    results: [{ device_id: SAMPLE_DEVICE.device_id, status: "skipped", apns_status: null, error_code: "dry_run", token_cleared: false }],
  });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("Mobile Devices Settings", () => {
  it("registers the devices settings page in SETTINGS_PAGES", () => {
    expect(isSettingsPage("devices")).toBe(true);
    expect(SETTINGS_PAGES.some((p) => p.id === "devices" && p.label === "Mobile Devices")).toBe(true);
  });

  it("encodes valid local SVG QR matrices without external calls", () => {
    const uri = "looper://pair?url=https%3A%2F%2Flooper.example.test&code=abc1234567890";
    const qr = encodeQrMatrix(uri);
    expect(qr.version).toBeGreaterThanOrEqual(2);
    expect(qr.size).toBe(qr.modules.length + 8);
    expect(qr.svgPath).toContain("M");
  });

  it("renders Remote Access status, direct TLS fingerprint, Relay state and supports mode-based QR pairing", async () => {
    vi.useFakeTimers();
    await render();

    expect(host.textContent).toContain("iPhone 16 Pro");
    expect(host.textContent).toContain("Remote Access (Direct-First & Optional Relay)");
    expect(host.querySelector('[data-testid="direct-cert-fp"]')?.textContent).toBe("a".repeat(64));
    expect(host.querySelector('[data-testid="relay-state-badge"]')?.textContent).toBe("Connected");
    expect(host.querySelector('[data-testid="relay-public-url"]')?.textContent).toBe("https://alice-mac.example.test");
    expect(host.textContent).toContain("Cloudflare Tunnel");
    expect(host.textContent).toContain("Tailscale Serve");

    const directOnlyBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Direct Only")!;
    await act(async () => {
      directOnlyBtn.click();
    });

    const generateBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Generate pairing QR"),
    )!;
    await act(async () => {
      generateBtn.click();
    });

    expect(createMobilePairingCode).toHaveBeenCalledWith({
      label: "",
      scope: "full",
      mode: "direct",
      public_url: undefined,
    });
    const svg = host.querySelector('svg[aria-label="Mobile pairing QR code"]');
    expect(svg).not.toBeNull();
    const endpointsEl = host.querySelector('[data-testid="pairing-endpoints-list"]');
    expect(endpointsEl?.textContent).toContain("https://192.168.1.50:8767");
    expect(endpointsEl?.textContent).toContain("TLS Pinned");
    expect(endpointsEl?.textContent).toContain("https://alice-mac.example.test");
    expect(host.querySelector('[data-testid="pairing-qr-card"]')?.textContent).toContain("s left");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(61_000);
    });
    expect(host.querySelector('[data-testid="pairing-qr-card"]')?.textContent).toContain("Expired");
  });

  it("saves direct access settings, joins Relay, and disables Relay", async () => {
    await render();

    const saveDirectBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Save direct settings"),
    )!;
    await act(async () => {
      saveDirectBtn.click();
    });
    expect(configureRemoteAccessDirect).toHaveBeenCalledWith({
      allow_private_lan_http: false,
      public_url: "",
      bonjour_enabled: true,
    });

    const joinForm = host.querySelector('[data-testid="relay-join-form"]') as HTMLFormElement;
    const secretInput = joinForm.querySelector('input[type="password"]') as HTMLInputElement;
    await act(async () => {
      setInputValue(secretInput, "looper_join_secret_123");
    });
    await act(async () => {
      joinForm.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(joinRemoteAccessRelay).toHaveBeenCalledWith({
      relay_url: "wss://relay.example.test/v1/tunnel",
      slug: "alice-mac",
      join_secret: "looper_join_secret_123",
    });

    const disableBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Disable Relay")!;
    await act(async () => {
      disableBtn.click();
    });
    expect(configureRemoteAccessRelay).toHaveBeenCalledWith({ enabled: false });
  });

  it("toggles device scope and revokes a paired device", async () => {
    vi.stubGlobal("confirm", vi.fn(() => true));
    await render();

    const scopeBtn = host.querySelector('button[aria-label="Switch scope for iPhone 16 Pro"]') as HTMLButtonElement;
    await act(async () => {
      scopeBtn.click();
    });
    expect(updateMobileDevice).toHaveBeenCalledWith({
      device_id: SAMPLE_DEVICE.device_id,
      scope: "read_only",
    });

    const revokeBtn = host.querySelector('button[aria-label="Revoke device iPhone 16 Pro"]') as HTMLButtonElement;
    await act(async () => {
      revokeBtn.click();
    });
    expect(revokeMobileDevice).toHaveBeenCalledWith(SAMPLE_DEVICE.device_id);
  });

  it("saves APNs push settings and runs dry-run test push", async () => {
    await render();
    const dryRunBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Dry-run push check"),
    )!;
    await act(async () => {
      dryRunBtn.click();
    });
    expect(testMobilePush).toHaveBeenCalledWith({ dry_run: true });
    expect(host.querySelector('[data-testid="push-test-result"]')?.textContent).toContain("Dry-run test: attempted 1");

    const saveBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Save APNs settings"),
    )!;
    await act(async () => {
      saveBtn.click();
    });
    expect(configureMobilePush).toHaveBeenCalled();
  });

  it("generates an iOS UDID QR watch, polls captured UDID, and detects USB-connected iOS devices", async () => {
    vi.useFakeTimers();
    vi.mocked(createIosUdidWatch).mockResolvedValue({
      watch_id: "udidw_test12345678",
      expires_at: "2026-12-16T06:00:00+00:00",
      ttl_seconds: 900,
      help_url: "http://127.0.0.1:8767/ios/udid?watch=udidw_test12345678",
      base_url: "http://127.0.0.1:8767",
      loopback_only: true,
      is_https: false,
      endpoints: [],
    });
    vi.mocked(pollIosUdidWatch).mockResolvedValue({
      watch_id: "udidw_test12345678",
      active: true,
      expires_at: "2026-12-16T06:00:00+00:00",
      captured: {
        udid: "00008140-0011223344556677",
        product: "iPhone17,1",
        version: "18.2",
        device_name: "My iPhone",
        source: "ota_profile",
        captured_at: "2026-12-16T05:45:00+00:00",
        synced_to_desktop: true,
      },
    });
    vi.mocked(detectUsbIosDevices).mockResolvedValue({
      supported: true,
      devices: [
        {
          udid: "00008130-00AABBCCDDEEFF11",
          name: "Desk iPhone",
          os_version: "18.2",
          model: "",
          source: "xctrace",
        },
      ],
    });

    await render();

    const udidCard = host.querySelector('[data-testid="ios-udid-helper-card"]');
    expect(udidCard?.textContent).toContain("/ios/udid");

    const qrBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("生成扫码获取二维码"),
    )!;
    await act(async () => {
      qrBtn.click();
    });

    expect(createIosUdidWatch).toHaveBeenCalledWith({ public_url: undefined });
    const qrPanel = host.querySelector('[data-testid="ios-udid-qr-panel"]');
    expect(qrPanel?.querySelector('svg[aria-label="iOS UDID help page QR code"]')).not.toBeNull();
    expect(qrPanel?.textContent).toContain("127.0.0.1");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2600);
    });
    expect(pollIosUdidWatch).toHaveBeenCalledWith("udidw_test12345678");
    const capturedEl = host.querySelector('[data-testid="ios-udid-captured-result"]');
    expect(capturedEl?.textContent).toContain("00008140-0011223344556677");
    expect(capturedEl?.textContent).toContain("iPhone17,1");

    const usbBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("检测本机 USB 设备"),
    )!;
    await act(async () => {
      usbBtn.click();
    });
    expect(detectUsbIosDevices).toHaveBeenCalled();
    const usbEl = host.querySelector('[data-testid="ios-usb-detect-result"]');
    expect(usbEl?.textContent).toContain("Desk iPhone");
    expect(usbEl?.textContent).toContain("00008130-00AABBCCDDEEFF11");
  });

  it("warns prominently on loopback-only QR pairing and paused Bonjour, and switches UDID endpoints via pills", async () => {
    vi.mocked(fetchRemoteAccessStatus).mockResolvedValue({
      ...SAMPLE_REMOTE_ACCESS,
      direct: {
        listen_host: "127.0.0.1",
        listen_port: 8767,
        tls_mode: "off",
        cert_sha256: null,
        allow_private_lan_http: false,
        public_url: "",
        bonjour_enabled: true,
        bonjour_active: false,
        loopback_only: true,
        advertised_urls: ["http://127.0.0.1:8767"],
      },
      relay: {
        ...SAMPLE_REMOTE_ACCESS.relay,
        enabled: false,
        state: "disabled",
        public_url: "",
      },
      recommended_endpoints: [{ url: "http://127.0.0.1:8767", kind: "direct_lan", tls_pinned: false }],
    });
    vi.mocked(createMobilePairingCode).mockResolvedValue({
      code: "pair-loopback-code-99",
      pairing_uri: "looper://pair?url=http%3A%2F%2F127.0.0.1%3A8767&code=pair-loopback-code-99&name=local-mac&ek=direct_lan",
      server_url: "http://127.0.0.1:8767",
      server_name: "local-mac",
      scope: "full",
      label: "",
      expires_at: new Date(Date.now() + 60_000).toISOString(),
      ttl_seconds: 60,
      endpoints: [{ url: "http://127.0.0.1:8767", kind: "direct_lan", tls_pinned: false }],
      cert_sha256: null,
      loopback_only: true,
    });
    vi.mocked(createIosUdidWatch).mockResolvedValue({
      watch_id: "udidw_multi999",
      expires_at: "2026-12-16T06:00:00+00:00",
      ttl_seconds: 900,
      help_url: "https://192.168.1.238:8767/ios/udid?watch=udidw_multi999",
      base_url: "https://192.168.1.238:8767",
      loopback_only: false,
      is_https: true,
      endpoints: [
        { url: "https://192.168.1.238:8767", kind: "direct_lan", tls_pinned: true },
        { url: "https://10.200.5.10:8767", kind: "direct_lan", tls_pinned: true },
        { url: "http://127.0.0.1:8767", kind: "direct_lan", tls_pinned: false },
      ],
    });

    await render();

    // 1. RemoteAccessCard shows inline warning when Bonjour is enabled but paused on 127.0.0.1.
    const bonjourWarn = host.querySelector('[data-testid="bonjour-loopback-warning"]');
    expect(bonjourWarn?.textContent).toContain("Bonjour LAN discovery is paused");
    expect(bonjourWarn?.textContent).toContain("127.0.0.1");

    // 2. PairingQrCard labels 127.0.0.1 as Local Simulator Only (NOT "LAN Direct") + renders warning box.
    const generateBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Generate pairing QR"),
    )!;
    await act(async () => {
      generateBtn.click();
    });

    const loopbackWarn = host.querySelector('[data-testid="pairing-loopback-warning"]');
    expect(loopbackWarn?.textContent).toContain("127.0.0.1");
    expect(loopbackWarn?.textContent).toContain("--host 0.0.0.0 --tls-self-signed");
    const endpointsEl = host.querySelector('[data-testid="pairing-endpoints-list"]');
    expect(endpointsEl?.textContent).toContain("Local Simulator Only");
    expect(endpointsEl?.textContent).not.toContain("LAN Direct");

    // 3. IosUdidHelperCard displays clickable endpoint pills for multiple non-loopback endpoints & switches QR URL.
    const udidBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("生成扫码获取二维码"),
    )!;
    await act(async () => {
      udidBtn.click();
    });

    const pillsContainer = host.querySelector('[data-testid="ios-udid-endpoint-pills"]');
    expect(pillsContainer).not.toBeNull();
    const pillButtons = [...pillsContainer!.querySelectorAll("button")];
    expect(pillButtons.map((b) => b.textContent?.trim())).toEqual([
      "https://192.168.1.238:8767",
      "https://10.200.5.10:8767",
    ]);
    expect(host.querySelector('[data-testid="ios-udid-qr-panel"]')?.textContent).toContain(
      "https://192.168.1.238:8767/ios/udid?watch=udidw_multi999",
    );

    await act(async () => {
      pillButtons[1].click();
    });
    expect(host.querySelector('[data-testid="ios-udid-qr-panel"]')?.textContent).toContain(
      "https://10.200.5.10:8767/ios/udid?watch=udidw_multi999",
    );
  });
});
