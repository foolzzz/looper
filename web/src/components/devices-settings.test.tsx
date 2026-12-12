// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DevicesSettingsSection } from "@/components/devices-settings";
import {
  configureMobilePush,
  createMobilePairingCode,
  fetchMobileDevices,
  fetchMobilePushStatus,
  revokeMobileDevice,
  testMobilePush,
  updateMobileDevice,
  type MobileDevice,
  type MobilePushStatus,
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

let root: Root;
let host: HTMLElement;

async function render() {
  await act(async () => {
    root.render(<DevicesSettingsSection />);
  });
}

beforeEach(() => {
  vi.mocked(fetchMobileDevices).mockResolvedValue({
    devices: [SAMPLE_DEVICE],
    default_server_url: "https://looper.example.test",
  });
  vi.mocked(fetchMobilePushStatus).mockResolvedValue(SAMPLE_PUSH);
  vi.mocked(createMobilePairingCode).mockResolvedValue({
    code: "pair-secret-code-1234",
    pairing_uri: "looper://pair?url=https%3A%2F%2Flooper.example.test&code=pair-secret-code-1234&name=looper.example.test",
    server_url: "https://looper.example.test",
    server_name: "looper.example.test",
    scope: "full",
    label: "Work iPhone",
    expires_at: new Date(Date.now() + 60_000).toISOString(),
    ttl_seconds: 60,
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

  it("generates a 60s pairing code with local SVG QR and countdown", async () => {
    vi.useFakeTimers();
    await render();
    expect(host.textContent).toContain("iPhone 16 Pro");
    expect(host.textContent).toContain("Cloudflare Tunnel");
    expect(host.textContent).toContain("Tailscale Serve");

    const generateBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Generate pairing QR"),
    )!;
    await act(async () => {
      generateBtn.click();
    });

    expect(createMobilePairingCode).toHaveBeenCalledWith({
      label: "",
      scope: "full",
      public_url: "https://looper.example.test",
    });
    const svg = host.querySelector('svg[aria-label="Mobile pairing QR code"]');
    expect(svg).not.toBeNull();
    expect(host.querySelector('[data-testid="pairing-qr-card"]')?.textContent).toContain("s left");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(61_000);
    });
    expect(host.querySelector('[data-testid="pairing-qr-card"]')?.textContent).toContain("Expired");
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
});
