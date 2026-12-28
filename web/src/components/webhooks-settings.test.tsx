// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WebhooksSettingsSection } from "@/components/webhooks-settings";
import { GlobalAttentionPill } from "@/components/global-attention-pill";
import {
  createWebhook,
  deleteWebhook,
  fetchWebhookDeliveries,
  fetchWebhooks,
  rotateWebhookSecret,
  testFireWebhook,
  updateWebhook,
  type WebhookDefinition,
  type WebhookDelivery,
} from "@/lib/api-webhooks";
import { attentionSettingsGet, fetchAttention } from "@/lib/api-attention";
import { SETTINGS_PAGES, isSettingsPage } from "@/lib/settings-pages";

vi.mock("@/lib/api-webhooks", async (original) => ({
  ...await original<typeof import("@/lib/api-webhooks")>(),
  fetchWebhooks: vi.fn(),
  createWebhook: vi.fn(),
  updateWebhook: vi.fn(),
  deleteWebhook: vi.fn(),
  rotateWebhookSecret: vi.fn(),
  fetchWebhookDeliveries: vi.fn(),
  testFireWebhook: vi.fn(),
}));

vi.mock("@/lib/api-attention", async (original) => ({
  ...await original<typeof import("@/lib/api-attention")>(),
  attentionSettingsGet: vi.fn(),
  fetchAttention: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SAMPLE_ENDPOINT_PATH = ["", "api", "webhooks", "gh-pr"].join("/");

const SAMPLE_WEBHOOK: WebhookDefinition = {
  webhook_id: "gh-pr",
  name: "GitHub PR 事件",
  enabled: true,
  secret_hint: "whsec_abcd…9999",
  signature_header: "X-Hub-Signature-256",
  where_rules: [{ path: "action", op: "eq", value: "opened" }],
  pick_paths: ["action", "pull_request.title"],
  subject_from: ["repository.full_name", "pull_request.number"],
  target_kind: "manager",
  target_manager_id: "manager",
  target_project_id: null,
  prompt_template: "请分析 PR 变更",
  endpoint_path: SAMPLE_ENDPOINT_PATH,
  created_at: "2026-12-15T00:00:00Z",
  updated_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_DELIVERY: WebhookDelivery = {
  delivery_id: "whd_001",
  webhook_id: "gh-pr",
  external_event_id: "evt-1",
  subject_key: "repository.full_name=acme/app|pull_request.number=7",
  status: "folded",
  target_ref: "session:webhook:gh-pr:1234567890abcdef",
  picked_payload: { action: "opened" },
  error: "",
  received_at: "2026-12-15T01:00:00Z",
};

let root: Root;
let host: HTMLElement;

beforeEach(() => {
  vi.mocked(fetchWebhooks).mockResolvedValue([SAMPLE_WEBHOOK]);
  vi.mocked(fetchWebhookDeliveries).mockResolvedValue([SAMPLE_DELIVERY]);
  vi.mocked(createWebhook).mockResolvedValue({
    webhook: SAMPLE_WEBHOOK,
    signing_secret: "whsec_one_time_secret_value_abc",
  });
  vi.mocked(rotateWebhookSecret).mockResolvedValue({
    webhook: SAMPLE_WEBHOOK,
    signing_secret: "whsec_rotated_secret_value_xyz",
  });
  vi.mocked(updateWebhook).mockResolvedValue({ ...SAMPLE_WEBHOOK, enabled: false });
  vi.mocked(deleteWebhook).mockResolvedValue("gh-pr");
  vi.mocked(testFireWebhook).mockResolvedValue({
    http_status: 200,
    status: "accepted",
    delivery_id: "whd_test",
    subject_key: "",
    target_ref: "session:webhook:gh-pr:whd_test",
  });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.clearAllMocks();
});

describe("WebhooksSettingsSection", () => {
  it("registers webhooks in SETTINGS_PAGES", () => {
    expect(isSettingsPage("webhooks")).toBe(true);
    expect(SETTINGS_PAGES.some((p) => p.id === "webhooks" && p.label === "Webhooks")).toBe(true);
  });

  it("lists webhooks, supports test fire, deliveries view, and one-time secret rotation", async () => {
    await act(async () => {
      root.render(<WebhooksSettingsSection />);
    });

    expect(host.textContent).toContain("GitHub PR 事件");
    expect(host.textContent).toContain(SAMPLE_ENDPOINT_PATH);

    // Trigger 1-click test fire
    const testFireBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("测试触发"))!;
    await act(async () => {
      testFireBtn.click();
    });
    expect(testFireWebhook).toHaveBeenCalledWith({ webhook_id: "gh-pr" });
    expect(fetchWebhookDeliveries).toHaveBeenCalledWith(
      { webhook_id: "gh-pr", limit: 30 },
      undefined,
    );
    expect(host.textContent).toContain("whd_001");
    expect(host.textContent).toContain("已折叠");

    // Rotate secret shows one-time signing secret banner
    const rotateBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("轮换密钥"))!;
    await act(async () => {
      rotateBtn.click();
    });
    expect(rotateWebhookSecret).toHaveBeenCalledWith("gh-pr");
    const banner = host.querySelector("[data-webhook-secret-banner]");
    expect(banner?.textContent).toContain("whsec_rotated_secret_value_xyz");
    expect(banner?.textContent).toContain("复制密钥");
  });

  it("creates a new webhook and reveals its one-time signing secret", async () => {
    vi.mocked(fetchWebhooks).mockResolvedValueOnce([]).mockResolvedValue([SAMPLE_WEBHOOK]);
    await act(async () => {
      root.render(<WebhooksSettingsSection />);
    });

    const newBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("新建 Webhook"))!;
    await act(async () => {
      newBtn.click();
    });

    const nameInput = host.querySelector<HTMLInputElement>('input[placeholder*="GitHub PR"]')!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(nameInput, "告警入口");
      nameInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const form = host.querySelector("form")!;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });

    expect(createWebhook).toHaveBeenCalledTimes(1);
    expect(host.querySelector("[data-webhook-secret-banner]")?.textContent).toContain(
      "whsec_one_time_secret_value_abc",
    );
  });
});

describe("GlobalAttentionPill", () => {
  it("skips attention summary when attention is disabled", async () => {
    vi.mocked(attentionSettingsGet).mockResolvedValue({ enabled: false });
    await act(async () => {
      root.render(<GlobalAttentionPill onJumpWork={vi.fn()} />);
    });
    expect(fetchAttention).not.toHaveBeenCalled();
    expect(host.querySelector("[data-global-attention-pill]")).toBeNull();
  });

  it("renders nothing when attention count is 0", async () => {
    vi.mocked(attentionSettingsGet).mockResolvedValue({ enabled: true });
    vi.mocked(fetchAttention).mockResolvedValue({
      read_at: "2026-12-15T00:00:00Z",
      total: 0,
      sections: [],
    });
    await act(async () => {
      root.render(<GlobalAttentionPill onJumpWork={vi.fn()} />);
    });
    expect(host.querySelector("[data-global-attention-pill]")).toBeNull();
  });

  it("renders a compact badge when total > 0 and jumps to #work-items on click", async () => {
    vi.mocked(attentionSettingsGet).mockResolvedValue({ enabled: true });
    vi.mocked(fetchAttention).mockResolvedValue({
      read_at: "2026-12-15T00:00:00Z",
      total: 5,
      sections: [],
    });
    const onJumpWork = vi.fn();
    await act(async () => {
      root.render(<GlobalAttentionPill onJumpWork={onJumpWork} />);
    });
    const pill = host.querySelector<HTMLButtonElement>("[data-global-attention-pill]")!;
    expect(pill).not.toBeNull();
    expect(pill.textContent).toContain("5");
    await act(async () => {
      pill.click();
    });
    expect(window.location.hash).toBe("#work-items");
    expect(onJumpWork).toHaveBeenCalledOnce();
  });
});
