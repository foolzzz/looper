// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DigitalEmployeeConfigPanel } from "@/components/digital-employee-config-panel";
import type { ManagerInfo } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/components/managers-settings", () => ({
  ManagerForm: () => <div data-mock-manager-form="">ManagerForm</div>,
  TemplateForm: () => <div data-mock-template-form="">TemplateForm</div>,
  TemplateRow: () => <div data-mock-template-row="">TemplateRow</div>,
}));

function makeManager(overrides: Partial<ManagerInfo> = {}): ManagerInfo {
  return {
    id: "manager",
    name: "值班专员",
    description: "",
    system_prompt: "",
    profile_id: null,
    profile_name: null,
    tools: "all",
    task_scope: "all",
    scope_project_ids: [],
    task_policy: "free",
    enabled: true,
    archived: false,
    builtin: true,
    revision: 1,
    idle_timeout_seconds: 1800,
    routing_aliases: [],
    routing_hint: "",
    routing_mode: "global",
    access_scope: "operator_only",
    default_scope_id: null,
    routing_priority: 100,
    templates: [],
    state: { running: true, busy: false, healthy: true, sync: "ok", sync_error: "" },
    spend: { today_usd: 0, last_7d_usd: 0, runs_today: 0 },
    created_at: "",
    updated_at: "",
    ...overrides,
  };
}

function setInputValue(input: HTMLInputElement, value: string) {
  const descriptor = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
  descriptor?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("DigitalEmployeeConfigPanel Split-to-Backoffice flow", () => {
  let host: HTMLDivElement;
  let root: Root;

  async function settle() {
    for (let i = 0; i < 6; i += 1) {
      await act(async () => {
        await Promise.resolve();
      });
    }
  }

  beforeEach(() => {
    window.localStorage.clear();
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("renders collapsed split-to-backoffice card for builtin secretary, previews dry-run counts, and confirms split", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url, body });

        if (url === "/api/v1/manager_persona/get") {
          return Response.json({ status: "ok", result: { name: "", address: "", tone: "", notes: "" } });
        }
        if (url === "/api/v1/role_configs/list") {
          return Response.json({ status: "ok", result: { roles: [] } });
        }
        if (url === "/api/v1/agent_settings/get") {
          return Response.json({ status: "ok", result: { roles: {} } });
        }
        if (url === "/api/v1/registry/view") {
          return Response.json({ status: "ok", result: { profiles: [], providers: [], runtimes: [] } });
        }
        if (url === "/api/v1/digital_employees/split_to_backoffice") {
          return Response.json({
            status: "ok",
            result: {
              dry_run: Boolean(body.dry_run),
              secretary_id: "manager",
              secretary_name: String(body.secretary_name || "前台秘书"),
              target_manager_id: `manager-${String(body.target_key)}`,
              target_name: String(body.target_name || body.target_key),
              reactivated_deleted: false,
              moved_templates: ["tpl-a", "tpl-b"],
              moved_playbooks: ["pb-oncall"],
              moved_chat_bindings: 2,
              moved_routing_rules: 3,
              moved_triggers: 1,
              moved_watches: 4,
              moved_ledger_items: 5,
              delegation_enabled: Boolean(body.enable_delegation),
            },
          });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    const reloadManagers = vi.fn(async () => {});
    const onConfigSaved = vi.fn();

    await act(async () => {
      root.render(
        <DigitalEmployeeConfigPanel
          manager={makeManager()}
          reloadManagers={reloadManagers}
          onConfigSaved={onConfigSaved}
          onDeleted={vi.fn()}
        />,
      );
    });
    await settle();

    // Collapsed by default to keep the config view clean
    const toggle = host.querySelector<HTMLButtonElement>("[data-split-backoffice-toggle]")!;
    expect(toggle).not.toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(host.querySelector("[data-split-backoffice-panel]")).toBeNull();

    // Expand panel
    await act(async () => { toggle.click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const panel = host.querySelector("[data-split-backoffice-panel]")!;
    expect(panel).not.toBeNull();

    // Target display name is prefilled from custom manager.name; secretary name defaults to 前台秘书
    const keyInput = panel.querySelector<HTMLInputElement>("[data-split-target-key]")!;
    const nameInput = panel.querySelector<HTMLInputElement>("[data-split-target-name]")!;
    const secInput = panel.querySelector<HTMLInputElement>("[data-split-secretary-name]")!;
    expect(nameInput.value).toBe("值班专员");
    expect(secInput.value).toBe("前台秘书");

    // Enter target key and run dry-run preview
    await act(async () => { setInputValue(keyInput, "domain-ops"); });
    const previewBtn = panel.querySelector<HTMLButtonElement>("[data-split-preview-btn]")!;
    await act(async () => { previewBtn.click(); });
    await settle();

    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/digital_employees/split_to_backoffice"
          && c.body.target_key === "domain-ops"
          && c.body.target_name === "值班专员"
          && c.body.secretary_name === "前台秘书"
          && c.body.dry_run === true,
      ),
    ).toBe(true);

    const summary = panel.querySelector("[data-split-preview-summary]")!;
    expect(summary).not.toBeNull();
    expect(summary.textContent).toContain("manager-domain-ops");
    expect(summary.textContent).toContain("模板: 2");
    expect(summary.textContent).toContain("职责手册: 1");
    expect(summary.textContent).toContain("群聊绑定: 2");
    expect(summary.textContent).toContain("路由规则: 3");
    expect(summary.textContent).toContain("触发器: 1");
    expect(summary.textContent).toContain("实体盯防: 4");
    expect(summary.textContent).toContain("账本条目: 5");

    // Confirm split -> sends dry_run: false and triggers reloadManagers + onConfigSaved
    const confirmBtn = panel.querySelector<HTMLButtonElement>("[data-split-confirm-btn]")!;
    expect(confirmBtn).not.toBeNull();
    await act(async () => { confirmBtn.click(); });
    await settle();

    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/digital_employees/split_to_backoffice"
          && c.body.target_key === "domain-ops"
          && c.body.dry_run === false,
      ),
    ).toBe(true);
    expect(reloadManagers).toHaveBeenCalledTimes(1);
    expect(onConfigSaved).toHaveBeenCalledTimes(1);
    expect(panel.querySelector('[role="status"]')?.textContent).toContain("已完成拆分");
  });

  it("omits split-to-backoffice card for non-builtin back-office employees", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: {} })));
    await act(async () => {
      root.render(
        <DigitalEmployeeConfigPanel
          manager={makeManager({ id: "manager-ops", name: "Ops Bot", builtin: false })}
          reloadManagers={vi.fn(async () => {})}
          onConfigSaved={vi.fn()}
          onDeleted={vi.fn()}
        />,
      );
    });
    await settle();
    expect(host.querySelector("[data-split-backoffice-toggle]")).toBeNull();
  });
});
