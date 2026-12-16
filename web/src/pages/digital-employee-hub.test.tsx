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
  }: {
    managerId: string;
    managerName: string;
    defaultOpen?: boolean;
  }) => (
    <div
      data-mock-studio=""
      data-manager-id={managerId}
      data-manager-name={managerName}
      data-default-open={String(Boolean(defaultOpen))}
    >
      Studio:{managerId}:{managerName}
    </div>
  ),
}));

vi.mock("@/components/intent-rules-settings", () => ({
  IntentRulesSettings: () => <div data-mock-intent-rules="">Mock Intent Rules</div>,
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
          const isOps = body.manager_id === "manager-ops";
          return Response.json({
            status: "ok",
            result: {
              proposals: isOps
                ? [
                    { proposal_id: "lp-ops-1", status: "pending" },
                    { proposal_id: "lp-ops-2", status: "pending" },
                  ]
                : [
                    { proposal_id: "lp-1", status: "pending" },
                    { proposal_id: "lp-2", status: "applied" },
                  ],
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

  it("loads roster, renders summary status badges, and switches selected digital employee", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    // Default manager is normalized from "管家" to "数字员工".
    const select = host.querySelector<HTMLSelectElement>('select[aria-label="选择数字员工"]')!;
    expect(select).not.toBeNull();
    expect(select.value).toBe("manager");
    expect(select.options[0].textContent).toContain("数字员工 (manager)");

    // Compact summary strip reflects active counts & governance states.
    expect(host.querySelector('[data-hub-stat="playbooks"]')?.textContent).toContain("2");
    expect(host.querySelector('[data-hub-stat="watches"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-hub-stat="proposals"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-hub-stat="dnd"]')?.textContent).toContain("已开启");
    expect(host.querySelector('[data-hub-stat="triage"]')?.textContent).toContain("已关闭");

    // Default tab renders DigitalEmployeeStudio opened for selected manager.
    const studio = host.querySelector("[data-mock-studio]")!;
    expect(studio.getAttribute("data-manager-id")).toBe("manager");
    expect(studio.getAttribute("data-manager-name")).toBe("数字员工");
    expect(studio.getAttribute("data-default-open")).toBe("true");

    // Switch dropdown to manager-ops -> reloads counts and passes new managerId to Studio.
    await act(async () => {
      select.value = "manager-ops";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await settle();

    expect(host.querySelector('[data-hub-stat="playbooks"]')?.textContent).toContain("1");
    expect(host.querySelector('[data-hub-stat="watches"]')?.textContent).toContain("0");
    expect(host.querySelector('[data-hub-stat="proposals"]')?.textContent).toContain("2");
    expect(host.querySelector("[data-mock-studio]")?.getAttribute("data-manager-id")).toBe("manager-ops");
    expect(host.querySelector("[data-mock-studio]")?.getAttribute("data-manager-name")).toBe("Ops Bot");
  });

  it("switches across all 3 tabs and updates Event Triage settings (including confirmation flow)", async () => {
    requireConfirmForTriage = true;
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    // Tab 2: Governance & Noise
    const govTab = host.querySelector<HTMLButtonElement>('button[data-hub-tab="governance"]')!;
    await act(async () => {
      govTab.click();
    });
    await settle();
    expect(host.textContent).toContain("数字员工主动治理预设");
    expect(host.querySelector("[data-event-triage-card]")).not.toBeNull();

    // Toggle Event Triage switch -> opens confirmation dialog -> confirm updates summary strip.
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

    // Tab 3: Intent Rules
    const intentsTab = host.querySelector<HTMLButtonElement>('button[data-hub-tab="intents"]')!;
    await act(async () => {
      intentsTab.click();
    });
    expect(host.querySelector("[data-mock-intent-rules]")).not.toBeNull();
  });

  it("translates headers, dropdown default label, summary badges, tabs, and triage card between EN and ZH", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeHubPage />);
    });
    await settle();

    expect(host.textContent).toContain("数字员工中心");
    expect(host.textContent).toContain("职责与盯防");
    expect(host.textContent).toContain("主动治理与降噪");
    expect(host.textContent).toContain("意图规则");

    await act(async () => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Digital Employee Hub");
    expect(host.textContent).toContain("Active Playbooks");
    expect(host.textContent).toContain("Active Watches");
    expect(host.textContent).toContain("Pending Proposals");
    expect(host.textContent).toContain("Proactive DND");
    expect(host.textContent).toContain("Event Triage");
    expect(host.textContent).toContain("Playbooks & Watches");
    expect(host.textContent).toContain("Governance & Noise");
    expect(host.textContent).toContain("Intent Rules");
    const select = host.querySelector<HTMLSelectElement>('select[aria-label="Select Digital Employee"]')!;
    expect(select.options[0].textContent).toContain("Digital Employee (manager)");

    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-hub-tab="governance"]')!.click();
    });
    expect(host.textContent).toContain("Enable Event Triage");
    expect(host.textContent).toContain("Max turns / day");
    expect(host.textContent).toContain("Save cap");
  });

  it("syncs L2 top tabs and selected employee with URL sub/query via onNavigate", async () => {
    const onNavigate = vi.fn();
    await act(async () => {
      root.render(<DigitalEmployeeHubPage sub="governance" query="" onNavigate={onNavigate} />);
    });
    await settle();

    expect(host.querySelector('button[data-hub-tab="governance"]')?.getAttribute("aria-selected")).toBe("true");
    expect(host.querySelector("[data-event-triage-card]")).not.toBeNull();

    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-hub-tab="intents"]')!.click();
    });
    expect(onNavigate).toHaveBeenCalledWith("intents", "");

    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[data-hub-tab="studio"]')!.click();
    });
    expect(onNavigate).toHaveBeenCalledWith("", "");
  });
});
