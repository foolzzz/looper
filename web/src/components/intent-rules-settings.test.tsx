// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { IntentRulesSettings, type IntentRuleItem } from "@/components/intent-rules-settings";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const RULE_1: IntentRuleItem = {
  id: "11111111-1111-4111-8111-111111111111",
  version: 2,
  enabled: true,
  position: 1,
  intent_type: "bug_report",
  scope: { kind: "all" },
  conditions: [],
  action: "push_for_confirmation",
  project_id: "proj-1",
  template_key: null,
};

describe("IntentRulesSettings", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.clear();
    vi.unstubAllGlobals();
  });

  it("lists rules, creates a new rule, toggles enabled state, and deletes a rule via preview + confirm", async () => {
    let rules: IntentRuleItem[] = [RULE_1];
    let generation = 3;
    const previews: Record<string, unknown>[] = [];
    const confirms: Record<string, unknown>[] = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = JSON.parse(String(init?.body ?? "{}"));
      if (url === "/api/v1/intent_rules/list") {
        return Response.json({
          status: "ok",
          result: {
            generation,
            runtime_ready: true,
            rules,
            fallback: { id: "fallback", position: rules.length + 1, intent_type: "any", action: "push_for_confirmation" },
            configurable_types: [
              { key: "bug_report", name: "缺陷反馈", enabled: true, available_when_rules_on: true },
              { key: "mr_review", name: "MR 评审", enabled: true, available_when_rules_on: true },
            ],
            projects: [{ id: "proj-1", name: "Demo", auto_task_daily_cap: 5, config_version: 1 }],
            templates: [{ workflow_key: "default_review", version: 1 }],
            settings: {
              enabled: true,
              intents_enabled: true,
              delivery_enabled: true,
              runtime_ready: true,
              generation,
              preconditions: [{ code: "intents_enabled", ok: true }],
            },
          },
        });
      }
      if (url === "/api/v1/intent_rules/preview") {
        previews.push(body);
        return Response.json({
          status: "ok",
          result: {
            preview_id: "22222222-2222-4222-8222-222222222222",
            expires_at: "2026-12-15T12:00:00Z",
            generation,
            required_acceptance: [],
            impact: { warnings: [] },
          },
        });
      }
      if (url === "/api/v1/intent_rules/confirm") {
        confirms.push(body);
        const lastChange = (previews.at(-1) as { change: Record<string, unknown> }).change;
        generation += 1;
        if (lastChange.kind === "rule_create") {
          const created = lastChange.rule as Omit<IntentRuleItem, "id" | "version">;
          rules = [...rules, { ...created, id: "33333333-3333-4333-8333-333333333333", version: 1 }];
        } else if (lastChange.kind === "rule_update") {
          const fields = lastChange.fields as Partial<IntentRuleItem>;
          rules = rules.map((r) => (r.id === lastChange.rule_id ? { ...r, ...fields, version: r.version + 1 } : r));
        } else if (lastChange.kind === "rule_delete") {
          rules = rules.filter((r) => r.id !== lastChange.rule_id);
        }
        return Response.json({ status: "ok", result: { generation, rules } });
      }
      throw new Error(`Unexpected request: ${url}`);
    }));

    await act(async () => root.render(<IntentRulesSettings />));

    expect(container.textContent).toContain("bug_report");
    expect(container.textContent).toContain("默认兜底");

    // Toggle existing rule off
    const toggle = container.querySelector('button[role="switch"][aria-label*="bug_report"]') as HTMLButtonElement;
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    await act(async () => toggle.click());
    expect((previews[0].change as Record<string, unknown>).kind).toBe("rule_update");
    expect(((previews[0].change as Record<string, unknown>).fields as Record<string, unknown>).enabled).toBe(false);
    expect(confirms).toHaveLength(1);

    // Open create form and add a record_only rule
    const addBtn = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes("新增规则"))!;
    await act(async () => addBtn.click());
    const actionSelect = container.querySelector('select[id$="-action"]') as HTMLSelectElement;
    await act(async () => {
      actionSelect.value = "record_only";
      actionSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const submitBtn = container.querySelector('button[type="submit"]') as HTMLButtonElement;
    await act(async () => submitBtn.click());
    expect((previews[1].change as Record<string, unknown>).kind).toBe("rule_create");
    expect(rules).toHaveLength(2);

    // Delete first rule
    const delBtn = container.querySelector('button[aria-label="删除规则 bug_report"]') as HTMLButtonElement;
    await act(async () => delBtn.click());
    expect((previews[2].change as Record<string, unknown>).kind).toBe("rule_delete");
    expect(rules).toHaveLength(1);
  });

  it("switches headers, badges, form controls, and fallback labels between EN and ZH via locale", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({
      status: "ok",
      result: {
        generation: 1,
        runtime_ready: true,
        rules: [RULE_1],
        fallback: { id: "fallback", position: 2, intent_type: "any", action: "push_for_confirmation" },
        configurable_types: [{ key: "bug_report", name: "Bug Report", enabled: true, available_when_rules_on: true }],
        projects: [{ id: "proj-1", name: "Demo", auto_task_daily_cap: 5, config_version: 1 }],
        templates: [{ workflow_key: "default_review", version: 1 }],
        settings: {
          enabled: true,
          intents_enabled: true,
          delivery_enabled: true,
          runtime_ready: true,
          generation: 1,
          preconditions: [{ code: "intents_enabled", ok: true }],
        },
      },
    })));

    await act(async () => root.render(<IntentRulesSettings />));
    expect(container.textContent).toContain("意图规则（Intent Rules）");
    expect(container.textContent).toContain("规则引擎已启用");
    expect(container.textContent).toContain("默认兜底");

    await act(async () => { applyLocale("en"); });
    expect(container.textContent).toContain("Intent Rules");
    expect(container.textContent).toContain("Rules engine enabled");
    expect(container.textContent).toContain("Add rule");
    expect(container.textContent).toContain("Push for confirmation");
    expect(container.textContent).toContain("Default fallback (#2): any intent");
    expect(container.querySelector('button[aria-label="Edit rule bug_report"]')).not.toBeNull();
    expect(container.querySelector('button[aria-label="Delete rule bug_report"]')).not.toBeNull();

    await act(async () => { applyLocale("zh"); });
    expect(container.textContent).toContain("规则引擎已启用");
    expect(container.textContent).toContain("默认兜底");
  });
});
