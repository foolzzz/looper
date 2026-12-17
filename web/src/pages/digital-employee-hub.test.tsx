// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DigitalEmployeeHubPage } from "@/pages/digital-employee-hub";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/components/digital-employee-studio", () => ({
  DigitalEmployeeStudio: ({
    managerId,
    managerName,
    defaultOpen,
    refreshToken = 0,
    focusTab = null,
  }: {
    managerId: string;
    managerName: string;
    defaultOpen?: boolean;
    refreshToken?: number;
    focusTab?: string | null;
  }) => (
    <div
      data-mock-studio=""
      data-manager-id={managerId}
      data-manager-name={managerName}
      data-default-open={String(Boolean(defaultOpen))}
      data-refresh-token={String(refreshToken)}
      data-focus-tab={focusTab ?? ""}
    >
      Studio:{managerId}:{managerName}
    </div>
  ),
}));

vi.mock("@/components/intent-rules-settings", () => ({
  IntentRulesSettings: () => <div data-mock-intent-rules="">Mock Intent Rules</div>,
}));

vi.mock("@/components/role-settings", () => ({
  RolesSection: ({ sub }: { sub?: string }) => (
    <div data-mock-roles-section="" data-sub={sub ?? ""}>
      Mock RolesSection
    </div>
  ),
}));

vi.mock("@/components/workflows", () => ({
  WorkflowsSection: () => <div data-mock-workflows-section="">Mock WorkflowsSection</div>,
}));

vi.mock("@/components/catalog-card", () => ({
  CatalogCard: () => <div data-mock-catalog-card="">Mock CatalogCard</div>,
}));

vi.mock("@/components/digital-employee-soul-view", () => ({
  DigitalEmployeeSoulView: ({
    managerId,
    onJumpToConfig,
  }: {
    managerId: string;
    onJumpToConfig: (target: string) => void;
  }) => (
    <div data-mock-soul-view="" data-manager-id={managerId}>
      SoulView:{managerId}
      <button type="button" data-mock-jump-persona="" onClick={() => onJumpToConfig("config:persona")}>
        Jump Persona
      </button>
    </div>
  ),
}));

vi.mock("@/components/digital-employee-config-panel", () => ({
  DigitalEmployeeConfigPanel: ({
    manager,
    focusSection,
  }: {
    manager: { id: string; name: string };
    focusSection?: string | null;
  }) => (
    <div data-mock-config-panel="" data-manager-id={manager.id} data-focus-section={focusSection ?? ""}>
      ConfigPanel:{manager.id}
    </div>
  ),
  DigitalEmployeeBindingsPanel: ({ manager }: { manager: { id: string } }) => (
    <div data-mock-bindings-panel="" data-manager-id={manager.id}>
      BindingsPanel:{manager.id}
    </div>
  ),
}));

interface CallRecord {
  url: string;
  body: Record<string, unknown>;
}

describe("DigitalEmployeeHubPage", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: CallRecord[];
  let triageState: { enabled: boolean; max_turns_per_day: number };
  let deliveryEnabled: boolean;
  let requireConfirmForTriage: boolean;
  let proposalsByManager: Record<string, Array<Record<string, unknown>>>;

  async function settle() {
    for (let i = 0; i < 6; i += 1) {
      await act(async () => {
        await Promise.resolve();
      });
    }
  }

  beforeEach(() => {
    window.localStorage.clear();
    calls = [];
    triageState = { enabled: false, max_turns_per_day: 12 };
    deliveryEnabled = true;
    requireConfirmForTriage = false;
    proposalsByManager = {
      manager: [
        {
          proposal_id: "lp-1",
          manager_id: "manager",
          target_kind: "playbook",
          target_ref: "pr-review",
          title: "Add CI check before approving PR",
          rationale: "Avoid approving PRs while checks are still queued",
          base_sha256: "abcdef0123456789abcdef0123456789",
          proposed_diff:
            "--- playbook/pr-review\n+++ playbook/pr-review\n@@ -1,2 +1,2 @@\n-1. Approve quickly.\n+1. Wait for CI green before approval.",
          proposed_content: "1. Wait for CI green before approval.",
          status: "pending",
          reviewer_note: "",
          created_at: "2026-12-16T00:00:00Z",
          updated_at: "2026-12-16T00:00:00Z",
        },
        {
          proposal_id: "lp-2",
          manager_id: "manager",
          target_kind: "knowledge_note",
          target_ref: "notes/deploy.md",
          title: "Applied note",
          rationale: "",
          base_sha256: "",
          proposed_diff: "",
          proposed_content: "",
          status: "applied",
          reviewer_note: "",
          created_at: "2026-12-16T00:00:00Z",
          updated_at: "2026-12-16T00:00:00Z",
        },
      ],
      "manager-ops": [
        {
          proposal_id: "lp-ops-1",
          manager_id: "manager-ops",
          target_kind: "knowledge_note",
          target_ref: "notes/oncall.md",
          title: "Capture latency spike runbook",
          rationale: "Learned from operator feedback",
          base_sha256: "1234567890abcdef",
          proposed_diff: "",
          proposed_content: "Check p99 latency and upstream queue depth.",
          status: "pending",
          reviewer_note: "",
          created_at: "2026-12-16T00:00:00Z",
          updated_at: "2026-12-16T00:00:00Z",
        },
        {
          proposal_id: "lp-ops-2",
          manager_id: "manager-ops",
          target_kind: "routing_rule",
          target_ref: "rule-alerts",
          title: "Route nightly noise to digest",
          rationale: "Reduce off-hours pages",
          base_sha256: "fedcba0987654321",
          proposed_diff: "@@ -1 +1 @@\n-page\n+digest",
          proposed_content: "digest",
          status: "pending",
          reviewer_note: "",
          created_at: "2026-12-16T00:00:00Z",
          updated_at: "2026-12-16T00:00:00Z",
        },
      ],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url, body });

        if (url === "/api/v1/managers/list") {
          return Response.json({
            status: "ok",
            result: {
              max_enabled: 4,
              managers: [
                { id: "manager", name: "管家", enabled: true },
                { id: "manager-ops", name: "Ops Bot", enabled: true },
              ],
            },
          });
        }
        if (url === "/api/v1/operator_chat/targets") {
          return Response.json({ status: "ok", result: { targets: [] } });
        }
        if (url === "/api/v1/digital_employees/playbooks_list") {
          const isOps = body.manager_id === "manager-ops";
          return Response.json({
            status: "ok",
            result: {
              playbooks: isOps
                ? [{ playbook_id: "pb-ops-1", enabled: true }]
                : [
                    { playbook_id: "pb-1", enabled: true },
                    { playbook_id: "pb-2", enabled: true },
                    { playbook_id: "pb-3", enabled: false },
                  ],
            },
          });
        }
        if (url === "/api/v1/digital_employees/watches_list") {
          const isOps = body.manager_id === "manager-ops";
          return Response.json({
            status: "ok",
            result: {
              watches: isOps
                ? []
                : [
                    { watch_id: "ew-1", state: "watching" },
                    { watch_id: "ew-2", state: "resolved" },
                  ],
            },
          });
        }
        if (url === "/api/v1/learning_proposals/list") {
          const mgr = String(body.manager_id || "manager");
          return Response.json({
            status: "ok",
            result: {
              proposals: proposalsByManager[mgr] ?? [],
            },
          });
        }
        if (url === "/api/v1/learning_proposals/decide") {
          const pid = String(body.proposal_id || "");
          const decision = String(body.decision || "");
          let updated: Record<string, unknown> | null = null;
          for (const list of Object.values(proposalsByManager)) {
            for (const item of list) {
              if (item.proposal_id === pid) {
                item.status = decision === "approve" ? "applied" : "rejected";
                updated = { ...item };
              }
            }
          }
          return Response.json({
            status: "ok",
            result: {
              proposal: updated,
              applied_playbook:
                decision === "approve" && updated?.target_kind === "playbook"
                  ? { playbook_id: "pb-1", slug: String(updated.target_ref), version: 2 }
                  : null,
              ready_for_vault_apply: decision === "approve" && updated?.target_kind === "knowledge_note",
              verified_base_sha256: String(updated?.base_sha256 ?? ""),
            },
          });
        }
        if (url === "/api/v1/proactive_delivery/get") {
          return Response.json({ status: "ok", result: { enabled: deliveryEnabled } });
        }
        if (url === "/api/v1/triage_settings/get") {
          return Response.json({ status: "ok", result: { ...triageState } });
        }
        if (url === "/api/v1/triage_settings/update") {
          if (requireConfirmForTriage) {
            return new Response(
              JSON.stringify({
                status: "needs_confirmation",
                confirmation_id: "conf-triage-1",
                expires_in_seconds: 60,
                impact: "Enable event triage and update daily turn limit?",
              }),
              { status: 202, headers: { "Content-Type": "application/json" } },
            );
          }
          if (typeof body.enabled === "boolean") triageState.enabled = body.enabled;
          if (typeof body.max_turns_per_day === "number") triageState.max_turns_per_day = body.max_turns_per_day;
          return Response.json({ status: "ok", result: { ...triageState } });
        }
        if (url === "/api/v1/confirm") {
          triageState = { enabled: true, max_turns_per_day: triageState.max_turns_per_day };
          return Response.json({ status: "ok", result: { ...triageState } });
        }
        if (url === "/api/v1/proactive_delivery/apply_preset") {
          deliveryEnabled = true;
          triageState.enabled = body.preset === "digital_employee_balanced";
          return Response.json({
            status: "ok",
            result: {
              applied: !body.dry_run,
              dry_run: Boolean(body.dry_run),
              preset: body.preset,
              changes: [],
            },
          });
        }
        throw new Error(`Unexpected request: ${url}`);
      }),
    );

    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    window.localStorage.clear();
    vi.unstubAllGlobals();
  });

  it("renders persistent left employee roster, filters items, shows status badges, and switches selected digital employee", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    // Persistent left roster pane partitions Front-Desk Secretary vs Back-Office Digital Employees;
    // default manager is normalized from "管家" to "前台秘书" with a "内置秘书" badge (never "主员工").
    const roster = host.querySelector("[data-employee-roster]")!;
    expect(roster).not.toBeNull();
    const frontDeskPartition = roster.querySelector('[data-roster-partition="frontdesk"]')!;
    const backOfficePartition = roster.querySelector('[data-roster-partition="backoffice"]')!;
    expect(frontDeskPartition).not.toBeNull();
    expect(backOfficePartition).not.toBeNull();
    expect(frontDeskPartition.textContent).toContain("前台接待");
    expect(backOfficePartition.textContent).toContain("后台数字员工");

    const mgrBtn = frontDeskPartition.querySelector<HTMLButtonElement>('[data-employee-roster-item="manager"]')!;
    const opsBtn = backOfficePartition.querySelector<HTMLButtonElement>('[data-employee-roster-item="manager-ops"]')!;
    expect(mgrBtn).not.toBeNull();
    expect(opsBtn).not.toBeNull();
    expect(mgrBtn.getAttribute("aria-selected")).toBe("true");
    expect(mgrBtn.textContent).toContain("前台秘书");
    expect(mgrBtn.querySelector("[data-employee-builtin-badge]")?.textContent).toBe("内置");
    expect(opsBtn.textContent).toContain("Ops Bot");
    expect(opsBtn.querySelector("[data-employee-builtin-badge]")).toBeNull();

    // Search filter narrows the roster list.
    const searchInput = roster.querySelector<HTMLInputElement>("[data-employee-roster-search]")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(searchInput, "Ops");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(roster.querySelector('[data-employee-roster-item="manager"]')).toBeNull();
    expect(roster.querySelector('[data-employee-roster-item="manager-ops"]')).not.toBeNull();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(searchInput, "");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    // Compact summary strip reflects ONLY employee-scoped counts (no global DND/triage or global tabs in Employee Mode).
    expect(host.querySelector('[data-hub-stat="playbooks"]')?.textContent).toContain("2");
    expect(host.querySelector('[data-hub-stat="watches"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-hub-stat="proposals"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-hub-stat="dnd"]')).toBeNull();
    expect(host.querySelector('[data-hub-stat="triage"]')).toBeNull();
    expect(host.querySelector('button[data-hub-tab="governance"]')).toBeNull();
    expect(host.querySelector('button[data-hub-tab="intents"]')).toBeNull();
    const employeeTabList = host.querySelector('[role="tablist"][aria-label="数字员工中心分区"]')!;
    expect([...employeeTabList.querySelectorAll('button[role="tab"]')].map((b) => b.getAttribute("data-hub-tab"))).toEqual([
      "studio",
      "config",
      "bindings",
    ]);

    // Default tab renders DigitalEmployeeStudio opened for selected manager.
    const studio = host.querySelector("[data-mock-studio]")!;
    expect(studio.getAttribute("data-manager-id")).toBe("manager");
    expect(studio.getAttribute("data-manager-name")).toBe("前台秘书");
    expect(studio.getAttribute("data-default-open")).toBe("true");

    // Click manager-ops in left roster -> reloads counts and passes new managerId to Studio.
    await act(async () => {
      roster.querySelector<HTMLButtonElement>('[data-employee-roster-item="manager-ops"]')!.click();
    });
    await settle();

    expect(host.querySelector('[data-hub-stat="playbooks"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-hub-stat="watches"]')?.textContent).toContain("0");
    expect(host.querySelector('[data-hub-stat="proposals"]')?.textContent).toContain("2");
    expect(host.querySelector("[data-mock-studio]")?.getAttribute("data-manager-id")).toBe("manager-ops");
    expect(host.querySelector("[data-mock-studio]")?.getAttribute("data-manager-name")).toBe("Ops Bot");

    // Switch to Prompt Assembly (SOUL.md) perspective and jump back to config:persona section.
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-hub-perspective="soul"]')!.click();
    });
    expect(host.querySelector("[data-mock-soul-view]")?.getAttribute("data-manager-id")).toBe("manager-ops");

    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-mock-jump-persona]")!.click();
    });
    const configPanel = host.querySelector("[data-mock-config-panel]")!;
    expect(configPanel.getAttribute("data-manager-id")).toBe("manager-ops");
    expect(configPanel.getAttribute("data-focus-section")).toBe("persona");

    // Switch to Skills & Channels tab.
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-hub-tab="bindings"]')!.click();
    });
    expect(host.querySelector("[data-mock-bindings-panel]")?.getAttribute("data-manager-id")).toBe("manager-ops");

    // Navigate to Roles & Workflows orchestration views directly inside #employee left rail.
    await act(async () => {
      roster.querySelector<HTMLButtonElement>('button[data-roster-orchestration="roles"]')!.click();
    });
    expect(host.querySelector("[data-mock-roles-section]")).not.toBeNull();

    await act(async () => {
      roster.querySelector<HTMLButtonElement>('button[data-roster-orchestration="workflows"]')!.click();
    });
    expect(host.querySelector("[data-mock-workflows-section]")).not.toBeNull();

    await act(async () => {
      roster.querySelector<HTMLButtonElement>('button[data-roster-orchestration="catalog"]')!.click();
    });
    expect(host.querySelector("[data-mock-catalog-card]")).not.toBeNull();

    // Clicking an employee in the roster returns from orchestration mode back to employee workspace.
    await act(async () => {
      roster.querySelector<HTMLButtonElement>('[data-employee-roster-item="manager"]')!.click();
    });
    await settle();
    expect(host.querySelector("[data-mock-bindings-panel]")?.getAttribute("data-manager-id")).toBe("manager");
  });

  it("opens global Governance & Intent Rules from the bottom Global Config nav and updates Event Triage settings (including confirmation flow)", async () => {
    requireConfirmForTriage = true;
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    // Global governance and intent tabs must NOT appear inside a selected Digital Employee's config tabs.
    expect(host.querySelector('button[data-hub-tab="governance"]')).toBeNull();
    expect(host.querySelector('button[data-hub-tab="intents"]')).toBeNull();

    // Enter Global Config -> Governance & Noise via the bottom left-rail nav.
    const govNavBtn = host.querySelector<HTMLButtonElement>('button[data-roster-orchestration="governance"]')!;
    await act(async () => {
      govNavBtn.click();
    });
    await settle();

    // In Global Config mode, no employee row is selected and no employee stats or studio tab leak into the right pane.
    expect(host.querySelector('[data-employee-roster-item="manager"]')?.getAttribute("aria-selected")).toBe("false");
    expect(host.querySelector('[data-employee-roster-item="manager-ops"]')?.getAttribute("aria-selected")).toBe("false");
    expect(host.querySelector("h1")?.textContent).toBe("全局配置");
    expect(host.querySelector('button[data-hub-tab="studio"]')).toBeNull();
    expect(host.querySelector('[data-hub-stat="playbooks"]')).toBeNull();
    expect(host.querySelector('[data-hub-stat="dnd"]')?.textContent).toContain("已开启");
    expect(host.querySelector('[data-hub-stat="triage"]')?.textContent).toContain("已关闭");
    expect(host.textContent).toContain("数字员工主动治理预设");
    expect(host.querySelector("[data-event-triage-card]")).not.toBeNull();

    // Toggle Event Triage switch -> opens confirmation dialog -> confirm updates global governance summary strip.
    const triageSwitch = host.querySelector<HTMLButtonElement>('button[role="switch"][aria-label="启用事件分诊"]')!;
    expect(triageSwitch.getAttribute("aria-checked")).toBe("false");
    await act(async () => {
      triageSwitch.click();
    });
    await settle();

    expect(host.textContent).toContain("确认变更事件分诊设置");
    expect(host.textContent).toContain("Enable event triage and update daily turn limit?");
    const confirmBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("确认生效"))!;
    await act(async () => {
      confirmBtn.click();
    });
    await settle();
    expect(calls.some((c) => c.url === "/api/v1/confirm" && c.body.confirmation_id === "conf-triage-1")).toBe(true);
    expect(host.querySelector('[data-hub-stat="triage"]')?.textContent).toContain("已开启 · 12/天");

    // Edit max_turns_per_day directly (when server does not require confirmation)
    requireConfirmForTriage = false;
    const capInput = host.querySelector<HTMLInputElement>('input[id$="-triage-cap"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(capInput, "25");
      capInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveCapBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("保存上限"))!;
    await act(async () => {
      saveCapBtn.click();
    });
    await settle();
    expect(calls.some((c) => c.url === "/api/v1/triage_settings/update" && c.body.max_turns_per_day === 25)).toBe(true);
    expect(host.querySelector('[data-hub-stat="triage"]')?.textContent).toContain("已开启 · 25/天");

    // Client-side validation blocks out-of-range max_turns_per_day
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(capInput, "250");
      capInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      saveCapBtn.click();
    });
    expect(host.querySelector("[data-event-triage-card] [role=alert]")?.textContent).toContain("1 到 100");

    // Switch to Intent Rules within Global Config.
    const intentsTab = host.querySelector<HTMLButtonElement>('button[data-hub-tab="intents"]')!;
    await act(async () => {
      intentsTab.click();
    });
    expect(host.querySelector("[data-mock-intent-rules]")).not.toBeNull();
  });

  it("translates headers, roster default label, summary badges, tabs, and triage card between EN and ZH", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    expect(host.textContent).toContain("数字员工");
    expect(host.textContent).toContain("职责与自治");
    expect(host.textContent).toContain("基础与模型");
    expect(host.textContent).toContain("技能与渠道");
    expect(host.textContent).toContain("Prompt 组装 (SOUL.md)");
    expect(host.querySelector("[data-employee-orchestration-nav]")?.textContent).toContain("全局配置");
    expect(host.querySelector("[data-employee-orchestration-nav]")?.textContent).toContain("主动治理与降噪");
    expect(host.querySelector("[data-employee-orchestration-nav]")?.textContent).toContain("意图规则");

    await act(async () => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Digital Employees");
    expect(host.textContent).toContain("Active Playbooks");
    expect(host.textContent).toContain("Active Watches");
    expect(host.textContent).toContain("Pending Proposals");
    expect(host.textContent).toContain("Playbooks & Watches");
    expect(host.textContent).toContain("Identity & Model");
    expect(host.textContent).toContain("Skills & Channels");
    expect(host.textContent).toContain("Prompt Assembly (SOUL.md)");
    expect(host.querySelector("[data-employee-orchestration-nav]")?.textContent).toContain("Global Config");
    expect(host.querySelector("[data-employee-orchestration-nav]")?.textContent).toContain("Governance & Noise");
    expect(host.querySelector("[data-employee-orchestration-nav]")?.textContent).toContain("Intent Rules");
    const roster = host.querySelector("[data-employee-roster]")!;
    expect(roster.querySelector('[data-roster-partition="frontdesk"]')?.textContent).toContain("Front-Desk Secretary");
    expect(roster.querySelector('[data-roster-partition="backoffice"]')?.textContent).toContain("Digital Employees");
    expect(roster.querySelector('[data-employee-roster-item="manager"]')?.textContent).toContain("Front-Desk Secretary");
    expect(roster.querySelector('[data-employee-roster-item="manager"] [data-employee-builtin-badge]')?.textContent).toBe("Built-in");

    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-roster-orchestration="governance"]')!.click();
    });
    await settle();
    expect(host.querySelector("h1")?.textContent).toBe("Global Configuration");
    expect(host.textContent).toContain("Proactive DND");
    expect(host.textContent).toContain("Event Triage");
    expect(host.textContent).toContain("Enable Event Triage");
    expect(host.textContent).toContain("Max turns / day");
    expect(host.textContent).toContain("Save cap");
  });

  it("syncs Global Config tabs and selected employee with URL sub/query via onNavigate", async () => {
    const onNavigate = vi.fn();
    await act(async () => {
      root.render(<DigitalEmployeeHubPage sub="governance" query="" onNavigate={onNavigate} />);
    });
    await settle();

    expect(host.querySelector('button[data-hub-tab="governance"]')?.getAttribute("aria-selected")).toBe("true");
    expect(host.querySelector('button[data-hub-tab="studio"]')).toBeNull();
    expect(host.querySelector("[data-event-triage-card]")).not.toBeNull();

    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-hub-tab="intents"]')!.click();
    });
    expect(onNavigate).toHaveBeenCalledWith("intents", "");

    await act(async () => {
      host.querySelector<HTMLElement>('[data-employee-roster-item="manager"]')!.click();
    });
    expect(onNavigate).toHaveBeenCalledWith("", "", false);
  });

  it("renders prominent Learning Proposal Diff Banner above Studio with syntax diff and 1-click Approve/Reject", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    const banner = host.querySelector("[data-learning-diff-banner]")!;
    expect(banner).not.toBeNull();
    expect(banner.className).toContain("border-warning/40");
    expect(banner.textContent).toContain("待确认纠偏学习提案 (1)");
    expect(banner.textContent).toContain("Add CI check before approving PR");
    expect(banner.querySelector("[data-proposal-target-badge]")?.textContent).toBe("职责手册");
    expect(banner.textContent).toContain("Avoid approving PRs while checks are still queued");

    // Syntax-colored unified diff lines using semantic theme tokens
    const diffViewer = banner.querySelector('[data-proposal-diff-viewer="lp-1"]')!;
    expect(diffViewer.querySelector('[data-diff-line-kind="add"]')?.className).toContain("bg-success/15 text-success");
    expect(diffViewer.querySelector('[data-diff-line-kind="del"]')?.className).toContain("bg-destructive/15");
    expect(diffViewer.querySelector('[data-diff-line-kind="hunk"]')?.className).toContain("bg-muted/80");

    // Collapsible toggle hides/restores proposal list
    const toggleBtn = banner.querySelector<HTMLButtonElement>("[data-learning-diff-toggle]")!;
    await act(async () => { toggleBtn.click(); });
    expect(toggleBtn.getAttribute("aria-expanded")).toBe("false");
    expect(host.querySelector('[data-learning-proposal-card="lp-1"]')).toBeNull();
    await act(async () => { toggleBtn.click(); });
    expect(toggleBtn.getAttribute("aria-expanded")).toBe("true");
    expect(host.querySelector('[data-learning-proposal-card="lp-1"]')).not.toBeNull();

    // 1-click Approve & Apply calls decide endpoint, refreshes counts & increments Studio refreshToken
    const approveBtn = host.querySelector<HTMLButtonElement>('button[data-proposal-approve="lp-1"]')!;
    await act(async () => { approveBtn.click(); });
    await settle();

    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/learning_proposals/decide"
          && c.body.proposal_id === "lp-1"
          && c.body.decision === "approve",
      ),
    ).toBe(true);
    expect(host.querySelector("[data-learning-diff-banner]")).toBeNull();
    expect(host.querySelector('[data-hub-stat="proposals"]')?.textContent).toContain("0");
    expect(host.querySelector("[data-mock-studio]")?.getAttribute("data-refresh-token")).toBe("1");

    // Switch to manager-ops via left roster (2 pending: Memory & Rule) and test 1-click Reject
    const opsRosterBtn = host.querySelector<HTMLButtonElement>('[data-employee-roster] [data-employee-roster-item="manager-ops"]')!;
    await act(async () => {
      opsRosterBtn.click();
    });
    await settle();

    const opsBanner = host.querySelector("[data-learning-diff-banner]")!;
    expect(opsBanner.textContent).toContain("待确认纠偏学习提案 (2)");
    const badges = [...opsBanner.querySelectorAll("[data-proposal-target-badge]")].map((el) => el.textContent);
    expect(badges).toEqual(["记忆笔记", "路由规则"]);
    // Empty diff falls back to proposed_content preview
    expect(opsBanner.querySelector('[data-proposal-diff-viewer="lp-ops-1"]')?.textContent).toContain(
      "Check p99 latency and upstream queue depth.",
    );

    // Switching to EN translates target badges to Memory / Rule
    await act(async () => {
      applyLocale("en");
    });
    expect([...opsBanner.querySelectorAll("[data-proposal-target-badge]")].map((el) => el.textContent)).toEqual([
      "Memory",
      "Rule",
    ]);
    await act(async () => {
      applyLocale("zh");
    });

    const rejectBtn = host.querySelector<HTMLButtonElement>('button[data-proposal-reject="lp-ops-2"]')!;
    await act(async () => { rejectBtn.click(); });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/learning_proposals/decide"
          && c.body.proposal_id === "lp-ops-2"
          && c.body.decision === "reject",
      ),
    ).toBe(true);
    expect(host.querySelector('[data-hub-stat="proposals"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-learning-proposal-card="lp-ops-2"]')).toBeNull();
  });
});

describe("DigitalEmployeeStudio Watches presets, Poll Now & 409 fingerprint-drifted gate guard", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: CallRecord[];
  let verifyMode: "drift" | "conflict" | "ok";
  let watchListFetches: number;

  async function settle() {
    for (let i = 0; i < 6; i += 1) {
      await act(async () => {
        await Promise.resolve();
      });
    }
  }

  beforeEach(() => {
    window.localStorage.clear();
    calls = [];
    verifyMode = "drift";
    watchListFetches = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url, body });

        if (url === "/api/v1/digital_employees/playbooks_list") {
          return Response.json({ status: "ok", result: { playbooks: [] } });
        }
        if (url === "/api/v1/digital_employees/triggers_list") {
          return Response.json({ status: "ok", result: { triggers: [] } });
        }
        if (url === "/api/v1/digital_employees/trust_list") {
          return Response.json({ status: "ok", result: { policies: [] } });
        }
        if (url === "/api/v1/digital_employees/role_templates_list") {
          return Response.json({ status: "ok", result: { templates: [] } });
        }
        if (url === "/api/v1/digital_employees/watches_list") {
          watchListFetches += 1;
          return Response.json({
            status: "ok",
            result: {
              watches: [
                {
                  watch_id: "ew-gate-1",
                  manager_id: "manager-ops",
                  entity_kind: "pull_request",
                  entity_ref: "org/repo#99",
                  state: "waiting_gate",
                  last_fingerprint: watchListFetches >= 2 && verifyMode === "drift" ? "newsha999" : "oldsha111",
                  attempt_count: 1,
                  max_attempts: 3,
                  human_takeover: false,
                  bot_allowlist: ["github-actions[bot]"],
                  metadata: {},
                  updated_at: "2026-12-16T00:00:00Z",
                  created_at: "2026-12-16T00:00:00Z",
                },
              ],
            },
          });
        }
        if (url === "/api/v1/digital_employees/watches_poll") {
          return Response.json({
            status: "ok",
            result: {
              polled: 1,
              changed: 1,
              resolved: 0,
              paused: 0,
              skipped: 0,
              errors: 0,
              results: [],
            },
          });
        }
        if (url === "/api/v1/digital_employees/watches_verify_fingerprint") {
          if (verifyMode === "drift") {
            return new Response(
              JSON.stringify({
                status: "error",
                error: {
                  code: "fingerprint_drifted",
                  message: "fingerprint drifted for watch 'ew-gate-1': expected 'oldsha111', current is 'newsha999'",
                },
              }),
              { status: 409, headers: { "Content-Type": "application/json" } },
            );
          }
          if (verifyMode === "conflict") {
            return new Response(
              JSON.stringify({
                status: "error",
                error: {
                  code: "conflict",
                  message: "invalid watch transition: 'resolved' -> 'acting'",
                },
              }),
              { status: 409, headers: { "Content-Type": "application/json" } },
            );
          }
          return Response.json({
            status: "ok",
            result: {
              verified: true,
              watch_id: "ew-gate-1",
              fingerprint: String(body.expected_fingerprint),
              state: "waiting_gate",
              action_permitted: true,
            },
          });
        }
        if (url === "/api/v1/digital_employees/watches_transition") {
          return Response.json({
            status: "ok",
            result: {
              watch: {
                watch_id: "ew-gate-1",
                manager_id: "manager-ops",
                entity_kind: "pull_request",
                entity_ref: "org/repo#99",
                state: "acting",
                last_fingerprint: String(body.fingerprint || "oldsha111"),
                attempt_count: 1,
                max_attempts: 3,
                human_takeover: false,
                bot_allowlist: [],
                metadata: {},
                updated_at: "2026-12-16T00:00:00Z",
                created_at: "2026-12-16T00:00:00Z",
              },
              circuit_breaker_tripped: false,
            },
          });
        }
        throw new Error(`Unexpected studio request: ${url}`);
      }),
    );

    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    window.localStorage.clear();
    vi.unstubAllGlobals();
  });

  it("supports Quick-Start presets, Poll Now, blocks approval on 409 fingerprint_drifted, and approves when verified", async () => {
    const { DigitalEmployeeStudio: RealStudio } = await vi.importActual<
      typeof import("@/components/digital-employee-studio")
    >("@/components/digital-employee-studio");

    await act(async () => {
      root.render(
        <RealStudio managerId="manager-ops" managerName="Ops Bot" defaultOpen collapsible={false} />,
      );
    });
    await settle();

    // Open Watches tab
    const watchesTab = host.querySelector<HTMLButtonElement>('button[data-studio-tab="watches"]')!;
    await act(async () => { watchesTab.click(); });
    await settle();

    // 1-Click Watch Presets populate sensible form defaults and use localized labels
    const ghPresetBtn = host.querySelector<HTMLButtonElement>('button[data-watch-preset="github_pr"]')!;
    expect(ghPresetBtn.textContent?.trim()).toBe("GitHub PR 盯防");
    await act(async () => { ghPresetBtn.click(); });
    const kindInput = host.querySelector<HTMLInputElement>('input[id$="-w-kind"]')!;
    const refInput = host.querySelector<HTMLInputElement>('input[id$="-w-ref"]')!;
    const botsInput = host.querySelector<HTMLInputElement>('input[id$="-w-bots"]')!;
    expect(kindInput.value).toBe("pull_request");
    expect(refInput.value).toBe("owner/repo#1");
    expect(botsInput.value).toContain("github-actions[bot]");

    const cliPresetBtn = host.querySelector<HTMLButtonElement>('button[data-watch-preset="command_cli"]')!;
    expect(cliPresetBtn.textContent?.trim()).toBe("Command CLI 盯防");
    await act(async () => { cliPresetBtn.click(); });
    expect(kindInput.value).toBe("command");
    expect(refInput.value).toBe("cmd:health-check");

    // Poll Now calls POST /api/v1/digital_employees/watches_poll and displays feedback
    const pollBtn = host.querySelector<HTMLButtonElement>("button[data-watch-poll-now]")!;
    await act(async () => { pollBtn.click(); });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/digital_employees/watches_poll"
          && c.body.manager_id === "manager-ops"
          && c.body.force === true,
      ),
    ).toBe(true);
    expect(host.textContent).toContain("巡检完成：共检查 1 项");

    // 409 fingerprint_drifted blocks transitionEntityWatch, displays dismissible drift warning, and reloads watches
    const fetchesBeforeDrift = watchListFetches;
    const verifyApproveBtn = host.querySelector<HTMLButtonElement>('button[data-watch-verify-approve="ew-gate-1"]')!;
    expect(verifyApproveBtn).not.toBeNull();
    await act(async () => { verifyApproveBtn.click(); });
    await settle();

    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/digital_employees/watches_verify_fingerprint"
          && c.body.watch_id === "ew-gate-1",
      ),
    ).toBe(true);
    expect(calls.some((c) => c.url === "/api/v1/digital_employees/watches_transition")).toBe(false);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("上游指纹已漂移，旧审批卡已失效，请重新评审");
    expect(watchListFetches).toBeGreaterThan(fetchesBeforeDrift);

    // Dismiss error alert via close button
    const dismissBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭错误提示"]')!;
    expect(dismissBtn).not.toBeNull();
    await act(async () => { dismissBtn.click(); });
    expect(host.querySelector('[role="alert"]')).toBeNull();

    // Generic 409 conflict (not fingerprint_drifted) surfaces server error without misreporting drift
    verifyMode = "conflict";
    const approveBtnForConflict = host.querySelector<HTMLButtonElement>('button[data-watch-verify-approve="ew-gate-1"]')!;
    await act(async () => { approveBtnForConflict.click(); });
    await settle();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("invalid watch transition");
    expect(host.querySelector('[role="alert"]')?.textContent).not.toContain("上游指纹已漂移");

    // When fingerprint matches, verify succeeds and transitions watch to acting
    verifyMode = "ok";
    const approveBtnAfterReload = host.querySelector<HTMLButtonElement>('button[data-watch-verify-approve="ew-gate-1"]')!;
    await act(async () => { approveBtnAfterReload.click(); });
    await settle();

    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/digital_employees/watches_transition"
          && c.body.watch_id === "ew-gate-1"
          && c.body.target_state === "acting",
      ),
    ).toBe(true);
  });

  it("renders peer employees without primary badges, supports inline rename, collapsed archived drawer, and reassign-delete", async () => {
    let roster: Array<Record<string, unknown>> = [
      { id: "manager", name: "Manager", enabled: true, builtin: true, archived: false },
      { id: "manager-ops", name: "Ops Bot", enabled: true, builtin: false, archived: false },
      { id: "manager-old", name: "Old Lead", enabled: false, builtin: false, archived: true },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url, body });

        if (url === "/api/v1/managers/list") {
          return Response.json({ status: "ok", result: { max_enabled: 8, managers: roster } });
        }
        if (url === "/api/v1/managers/update") {
          const mid = String(body.manager_id);
          const fields = (body.fields ?? {}) as Record<string, unknown>;
          roster = roster.map((m) => (m.id === mid ? { ...m, ...fields } : m));
          const updated = roster.find((m) => m.id === mid);
          return Response.json({ status: "ok", result: { manager: updated } });
        }
        if (url === "/api/v1/managers/delete") {
          const mid = String(body.manager_id);
          roster = roster.filter((m) => m.id !== mid);
          return Response.json({ status: "ok", result: { max_enabled: 8, managers: roster } });
        }
        if (url === "/api/v1/manager_persona/get") {
          return Response.json({ status: "ok", result: { name: "", address: "", tone: "", notes: "" } });
        }
        if (url === "/api/v1/digital_employees/playbooks_list") {
          return Response.json({ status: "ok", result: { playbooks: [] } });
        }
        if (url === "/api/v1/digital_employees/watches_list") {
          return Response.json({ status: "ok", result: { watches: [] } });
        }
        if (url === "/api/v1/learning_proposals/list") {
          return Response.json({ status: "ok", result: { proposals: [] } });
        }
        if (url === "/api/v1/proactive_delivery/get") {
          return Response.json({ status: "ok", result: { enabled: false } });
        }
        if (url === "/api/v1/triage_settings/get") {
          return Response.json({ status: "ok", result: { enabled: false, max_turns_per_day: 10 } });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    await act(async () => {
      root.render(<DigitalEmployeeHubPage sub="" />);
    });
    await settle();

    // No primary/default employee hierarchy badges anywhere
    expect(host.textContent).not.toContain("主员工");
    expect(host.textContent).not.toContain("默认主员工");
    expect(host.textContent).not.toContain("Default Employee");

    // Archived employee is collapsed by default inside the Archived drawer
    expect(host.querySelector('[data-employee-roster-item="manager-old"]')).toBeNull();
    const archivedToggle = host.querySelector<HTMLButtonElement>("[data-employee-archived-toggle]")!;
    expect(archivedToggle).not.toBeNull();
    expect(archivedToggle.getAttribute("aria-expanded")).toBe("false");

    // Header inline rename works on default employee ("manager")
    const renameBtn = host.querySelector<HTMLButtonElement>("[data-employee-header-rename]")!;
    expect(renameBtn).not.toBeNull();
    await act(async () => {
      renameBtn.click();
    });
    const renameInput = host.querySelector<HTMLInputElement>("[data-employee-header-rename-input]")!;
    expect(renameInput).not.toBeNull();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
      setter?.call(renameInput, "协同助手");
      renameInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveRenameBtn = host.querySelector<HTMLButtonElement>('button[aria-label="保存名称"]')!;
    await act(async () => {
      saveRenameBtn.click();
    });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/managers/update"
          && c.body.manager_id === "manager"
          && (c.body.fields as Record<string, unknown>)?.name === "协同助手",
      ),
    ).toBe(true);

    // Expand Archived drawer, restore and then delete disabled employee with reassign_dependents=true
    await act(async () => {
      archivedToggle.click();
    });
    await settle();
    const oldItem = host.querySelector<HTMLElement>('[data-employee-roster-item="manager-old"]')!;
    expect(oldItem).not.toBeNull();

    const restoreBtn = host.querySelector<HTMLButtonElement>('[data-roster-archive-btn="manager-old"]')!;
    await act(async () => {
      restoreBtn.click();
    });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/managers/update"
          && c.body.manager_id === "manager-old"
          && (c.body.fields as Record<string, unknown>)?.archived === false,
      ),
    ).toBe(true);

    const deleteBtn = host.querySelector<HTMLButtonElement>('[data-roster-delete-btn="manager-old"]')!;
    await act(async () => {
      deleteBtn.click();
    });
    await settle();
    const confirmDelete = host.querySelector<HTMLButtonElement>("[data-confirm-delete-employee]")!;
    expect(confirmDelete).not.toBeNull();
    await act(async () => {
      confirmDelete.click();
    });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/managers/delete"
          && c.body.manager_id === "manager-old"
          && c.body.reassign_dependents === true,
      ),
    ).toBe(true);
  });
});
