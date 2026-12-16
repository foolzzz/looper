// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DigitalEmployeeSoulView } from "@/components/digital-employee-soul-view";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

interface CallRecord {
  url: string;
  body: Record<string, unknown>;
}

describe("DigitalEmployeeSoulView", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: CallRecord[];

  async function settle() {
    for (let i = 0; i < 6; i += 1) {
      await act(async () => {
        await Promise.resolve();
      });
    }
  }

  beforeEach(() => {
    window.localStorage.clear();
    applyLocale("zh");
    calls = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url, body });

        if (url === "/api/v1/digital_employees/soul_assembly") {
          const audience = String(body.audience || "operator");
          const sample = String(body.sample_message || "");
          const matched = sample.toLowerCase().includes("review")
            ? [
                {
                  playbook: {
                    playbook_id: "pb-1",
                    manager_id: String(body.manager_id || "manager"),
                    slug: "pr-review",
                    title: "PR Review Checklist",
                    trigger_keywords: ["review", "PR"],
                    sop_markdown: "1. Verify CI green.\n2. Check tests.",
                    required_tools: ["looper_tasks"],
                    stakes_level: "medium",
                    enabled: true,
                    version: 1,
                    updated_at: null,
                  },
                  score: 10,
                  matched_keywords: ["review"],
                  rendered_markdown: "### Playbook: PR Review Checklist",
                  truncated: false,
                },
              ]
            : [];

          return Response.json({
            status: "ok",
            result: {
              employee: {
                manager_id: String(body.manager_id || "manager"),
                name: "数字员工",
                description: "Unified primary digital employee",
                builtin: true,
                enabled: true,
                tools: "all",
                task_scope: "all",
                task_policy: "free",
                routing_mode: "global",
                routing_aliases: ["main"],
                routing_hint: "",
                routing_priority: 100,
                access_scope: "operator_only",
                default_scope_id: null,
                profile_id: "prof-default",
                profile_name: "Default Profile",
                runtime: "claude_cli",
                model: "",
                system_prompt_mode: "append",
                profile_warning: "",
                active_watches: 1,
                enabled_playbooks: 1,
                mounted_installs: 2,
              },
              audience,
              sample_message: sample,
              budget: {
                system_prompt_chars: 1850,
                initial_turn_context_chars: audience === "group" ? 80 : 320,
                triggered_playbooks_chars: matched.length ? 120 : 0,
                total_initial_chars: (audience === "group" ? 1930 : 2170) + (matched.length ? 120 : 0),
                estimated_tokens: 620,
                core_soul_chars: 1620,
                recommended_soul_max_chars: 1500,
                needs_prompt_diet: true,
              },
              layers: [
                {
                  layer_id: "runtime_profile",
                  order: 1,
                  envelope: "system_prompt",
                  title_zh: "运行时与模型基座 (Agent Profile)",
                  title_en: "Runtime & Agent Profile",
                  source: "agent_settings + profile_registry",
                  status: audience === "group" ? "omitted" : "active",
                  status_reason: audience === "group" ? "Omitted in shared group" : "Default profile active",
                  status_reason_zh: audience === "group" ? "共享群聊已隔离" : "默认配置方案生效",
                  status_reason_en: audience === "group" ? "Omitted in shared group" : "Default profile active",
                  chars: audience === "group" ? 0 : 120,
                  sha256: "aaaa1111bbbb2222",
                  edit_target: "config:profile",
                  default_expanded: false,
                  content: "Harness active.",
                },
                {
                  layer_id: "core_soul",
                  order: 2,
                  envelope: "system_prompt",
                  title_zh: "核心职责提示词 (SOUL)",
                  title_en: "Core Responsibility Prompt (SOUL)",
                  source: "role_configs[manager]",
                  status: "active",
                  status_reason: "Injected into every session",
                  status_reason_zh: "已注入核心提示词",
                  status_reason_en: "Injected into every session",
                  chars: 1620,
                  sha256: "cccc3333dddd4444",
                  edit_target: "config:prompt",
                  default_expanded: true,
                  content: "You are the unified Digital Employee.",
                },
                {
                  layer_id: "on_demand_playbooks",
                  order: 7,
                  envelope: "turn_context",
                  title_zh: "按需职责手册 (On-Demand Playbooks)",
                  title_en: "On-Demand Playbooks",
                  source: "playbooks (1 enabled)",
                  status: matched.length ? "active" : "standby",
                  status_reason: matched.length ? "Matched 1 Playbook" : "1 enabled Playbook on standby",
                  status_reason_zh: matched.length ? "已命中 1 份手册" : "1 份手册待命",
                  status_reason_en: matched.length ? "Matched 1 Playbook" : "1 enabled Playbook on standby",
                  chars: matched.length ? 120 : 0,
                  sha256: "eeee5555ffff6666",
                  edit_target: "studio:playbooks",
                  default_expanded: matched.length > 0,
                  content: matched.length ? "### Playbook: PR Review Checklist" : "- pr-review",
                },
              ],
              playbook_index: [
                {
                  playbook_id: "pb-1",
                  slug: "pr-review",
                  title: "PR Review Checklist",
                  trigger_keywords: ["review", "PR"],
                  stakes_level: "medium",
                  enabled: true,
                  sop_chars: 120,
                },
              ],
              matched_playbooks: matched,
              soul_markdown: "---\nemployee_id: manager\n---\n\n# SOUL.md — 数字员工 (`manager`)\n",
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

  it("renders assembly pipeline, switches audience, simulates sample message, switches to SOUL.md, and jumps to config", async () => {
    const onJumpToConfig = vi.fn();
    const onOpenPromptDiet = vi.fn();

    await act(async () => {
      root.render(
        <DigitalEmployeeSoulView
          managerId="manager"
          onJumpToConfig={onJumpToConfig}
          onOpenPromptDiet={onOpenPromptDiet}
        />,
      );
    });
    await settle();

    // Pipeline renders layers, budget, and Prompt Diet recommendation
    expect(host.querySelector("[data-soul-pipeline]")).not.toBeNull();
    expect(host.querySelector('[data-soul-layer="core_soul"]')?.textContent).toContain("You are the unified Digital Employee.");
    expect(host.querySelector('[data-soul-layer="core_soul"]')?.textContent).toContain("已注入核心提示词");
    expect(host.querySelector("[data-soul-budget]")?.textContent).toContain("SOUL 偏长");

    // Click Prompt Diet shortcut
    const dietBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("去瘦身"))!;
    await act(async () => {
      dietBtn.click();
    });
    expect(onOpenPromptDiet).toHaveBeenCalledTimes(1);

    // Click Edit on core_soul layer -> triggers onJumpToConfig("config:prompt")
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-soul-edit-layer="core_soul"]')!.click();
    });
    expect(onJumpToConfig).toHaveBeenCalledWith("config:prompt");

    // Switch audience to Shared Group -> calls soul_assembly with audience="group"
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-soul-audience="group"]')!.click();
    });
    await settle();
    expect(
      calls.some((c) => c.url === "/api/v1/digital_employees/soul_assembly" && c.body.audience === "group"),
    ).toBe(true);
    expect(
      host.querySelector('[data-soul-layer="runtime_profile"]')?.getAttribute("data-layer-status"),
    ).toBe("omitted");

    // Simulate first user message -> triggers on-demand Playbook match
    const sampleInput = host.querySelector<HTMLInputElement>("[data-soul-sample-input]")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(
        sampleInput,
        "Please review this PR",
      );
      sampleInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const form = sampleInput.closest("form")!;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await settle();

    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/digital_employees/soul_assembly" &&
          c.body.sample_message === "Please review this PR",
      ),
    ).toBe(true);
    expect(host.querySelector("[data-soul-simulation-result]")?.textContent).toContain("pr-review");

    // Switch to SOUL.md document view
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-soul-subview="markdown"]')!.click();
    });
    expect(host.querySelector("[data-soul-markdown-view]")?.textContent).toContain("# SOUL.md — 数字员工");
  });
});
