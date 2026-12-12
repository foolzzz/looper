// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RoutingSettingsSection } from "@/components/routing-settings";
import * as api from "@/lib/api";
import * as routingApi from "@/lib/routing-rules-api";
import { isSettingsPage, SETTINGS_PAGES } from "@/lib/settings-pages";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchChannelConfigs: vi.fn(),
  fetchManagers: vi.fn(),
}));

vi.mock("@/lib/routing-rules-api", async (original) => ({
  ...(await original<typeof import("@/lib/routing-rules-api")>()),
  fetchRoutingRules: vi.fn(),
  createRoutingRule: vi.fn(),
  updateRoutingRule: vi.fn(),
  deleteRoutingRule: vi.fn(),
  simulateRouting: vi.fn(),
  fetchRoutingMetrics: vi.fn(),
}));

const coreApi = vi.mocked(api);
const rulesApi = vi.mocked(routingApi);

describe("RoutingSettingsSection", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.clearAllMocks();
    coreApi.fetchChannelConfigs.mockResolvedValue([
      {
        channel_id: "channel-lark_bot",
        channel_type: "lark_bot",
        display_name: "Lark Bot",
        enabled: true,
        routing_mode: "global_router",
        default_admit_mode: "mention_only",
        reply_attribution: "prefix",
        handoff_context_turns: 0,
        config: {},
        manager_id: "manager",
        manager_name: "Default",
        builtin: true,
        created_at: "2026-12-12T00:00:00Z",
        updated_at: "2026-12-12T00:00:00Z",
      },
    ]);
    coreApi.fetchManagers.mockResolvedValue([
      {
        id: "manager",
        name: "Default",
        description: "",
        enabled: true,
        builtin: true,
        routing_mode: "global",
        access_scope: "operator_only",
      } as api.ManagerInfo,
      {
        id: "manager-ops",
        name: "Ops Bot",
        description: "Production alerts",
        enabled: true,
        builtin: false,
        routing_mode: "global",
        access_scope: "all_admitted",
      } as api.ManagerInfo,
    ]);
    rulesApi.fetchRoutingRules.mockResolvedValue([
      {
        id: "rule-p0",
        name: "Route P0 alerts",
        enabled: true,
        priority: 10,
        channel_id: "channel-lark_bot",
        channel_type: null,
        chat_id: null,
        chat_kind: "group",
        trigger_kind: null,
        sender_kind: null,
        text_regex: "(?i)\\bP0\\b",
        action: "route_to",
        target_manager_id: "manager-ops",
        pool_manager_ids: [],
        created_at: "2026-12-12T00:00:00Z",
        updated_at: "2026-12-12T00:00:00Z",
      },
    ]);
    rulesApi.fetchRoutingMetrics.mockResolvedValue({
      total: 10,
      routed: 7,
      ignored: 3,
      ignore_rate: 0.3,
      fallback_rate: 0.1,
      rate_limited_count: 1,
      r0_pruned_total: 4,
      by_layer: { rule_route: 4, intent_router: 3, rule_ignore: 3 },
      by_manager: { "manager-ops": 5, manager: 2 },
      r4_calls: 6,
      r4_latency_p50_ms: 180,
      r4_latency_p95_ms: 420,
      r4_error_count: 2,
      r4_error_rate: 0.333,
      r4_alert: true,
    });
    rulesApi.createRoutingRule.mockResolvedValue({
      id: "rule-new",
      name: "Silence noise",
      enabled: true,
      priority: 50,
      channel_id: null,
      channel_type: null,
      chat_id: null,
      chat_kind: null,
      trigger_kind: "ambient",
      sender_kind: null,
      text_regex: "^ok$",
      action: "ignore",
      target_manager_id: null,
      pool_manager_ids: [],
      created_at: "2026-12-12T00:00:00Z",
      updated_at: "2026-12-12T00:00:00Z",
    });
    rulesApi.updateRoutingRule.mockResolvedValue({
      id: "rule-p0",
      name: "Route P0 alerts",
      enabled: false,
      priority: 10,
      channel_id: "channel-lark_bot",
      channel_type: null,
      chat_id: null,
      chat_kind: "group",
      trigger_kind: null,
      sender_kind: null,
      text_regex: "(?i)\\bP0\\b",
      action: "route_to",
      target_manager_id: "manager-ops",
      pool_manager_ids: [],
      created_at: "2026-12-12T00:00:00Z",
      updated_at: "2026-12-12T00:00:00Z",
    });
    rulesApi.deleteRoutingRule.mockResolvedValue({ rule_id: "rule-p0", deleted: true });
    rulesApi.simulateRouting.mockResolvedValue({
      action: "route",
      manager_id: "manager-ops",
      route_layer: "rule_route",
      matched_rule_id: "rule-p0",
      matched_rule_name: "Route P0 alerts",
      confidence: null,
      reason: "rule:rule-p0",
      r0_eligible_ids: ["manager-ops"],
      auto_pool_ids: ["manager-ops"],
      effective_scope_id: "task_reader",
      latency_ms: 1.4,
    });

    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async () => {
    await act(async () => {
      root.render(<RoutingSettingsSection />);
    });
  };

  it("registers the Routing page in SETTINGS_PAGES", () => {
    expect(isSettingsPage("routing")).toBe(true);
    expect(SETTINGS_PAGES.some((p) => p.id === "routing" && p.label === "Routing")).toBe(true);
  });

  it("renders routing metrics with R4 alert, rules list, and dry-run simulator results", async () => {
    await render();

    expect(container.textContent).toContain("Routing metrics");
    expect(container.textContent).toContain("R4 LLM router error rate is elevated");
    expect(container.textContent).toContain("Route P0 alerts");
    expect(container.textContent).toContain("route → Ops Bot");

    // Run dry-run simulation
    const simInput = container.querySelector('input[placeholder*="P0 database"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(simInput, "P0 outage");
      simInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });

    expect(rulesApi.simulateRouting).toHaveBeenCalledWith(
      expect.objectContaining({
        channel_id: "channel-lark_bot",
        text: "P0 outage",
      }),
    );
    expect(container.textContent).toContain("rule_route");
    expect(container.textContent).toContain("scope: task_reader");
    expect(container.textContent).toContain("rule-p0");
  });

  it("creates, toggles, and deletes routing rules", async () => {
    await render();

    // Open create form and submit an ignore rule
    const newBtn = Array.from(container.querySelectorAll("button")).find((b) => b.textContent?.includes("New rule"))!;
    await act(async () => newBtn.click());

    const nameInput = container.querySelector('input[placeholder="Route P0 alerts to Ops"]') as HTMLInputElement;
    const actionSelect = [...container.querySelectorAll("label")]
      .find((l) => l.textContent === "Action")!
      .parentElement!.querySelector("select") as HTMLSelectElement;

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(nameInput, "Silence noise");
      nameInput.dispatchEvent(new Event("input", { bubbles: true }));
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(actionSelect, "ignore");
      actionSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    const createBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Create rule"),
    )!;
    await act(async () => createBtn.click());

    expect(rulesApi.createRoutingRule).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Silence noise",
        action: "ignore",
        target_manager_id: null,
        pool_manager_ids: [],
      }),
    );

    // Toggle existing rule
    const toggle = container.querySelector('button[aria-label="Enable rule Route P0 alerts"]') as HTMLButtonElement;
    await act(async () => toggle.click());
    expect(rulesApi.updateRoutingRule).toHaveBeenCalledWith("rule-p0", { enabled: false });

    // Delete existing rule
    const delBtn = container.querySelector('button[aria-label="Delete rule Route P0 alerts"]') as HTMLButtonElement;
    await act(async () => delBtn.click());
    expect(rulesApi.deleteRoutingRule).toHaveBeenCalledWith("rule-p0");
  });
});
