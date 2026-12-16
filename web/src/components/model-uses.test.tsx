// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ModelUsesSection } from "@/components/model-uses";
import { MODEL_USE_REGISTRY } from "@/components/model-uses.registry.generated";
import { SettingsPage } from "@/pages/settings";
import {
  clearModelUse,
  fetchModelUses,
  setModelUse,
  type ModelUseItem,
  type ModelUsesListResult,
  type ModelUseWriteResult,
} from "@/lib/api-model-uses";
import { callV1, V1Error } from "@/lib/v1";
import { SETTINGS_PAGES, isSettingsPage, settingsHref } from "@/lib/settings-pages";

vi.mock("@/lib/api-model-uses", async (original) => ({
  ...await original<typeof import("@/lib/api-model-uses")>(),
  fetchModelUses: vi.fn(),
  setModelUse: vi.fn(),
  clearModelUse: vi.fn(),
}));

vi.mock("@/lib/v1", async (original) => ({
  ...await original<typeof import("@/lib/v1")>(),
  callV1: vi.fn(),
}));

beforeEach(() => {
  vi.mocked(callV1).mockImplementation(async (path) => path === "/api/v1/runs/list" ? { records: [] } : {
    modes: [], assignments: {}, matching_keys: [], current_key: null, operator: true,
  });
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const ZERO_OVERRIDES = { project: 0, task: 0, schedule: 0, manager: 0, conversation: 0 };

function makeUse(overrides: Partial<ModelUseItem> & Pick<ModelUseItem, "id" | "role" | "group">): ModelUseItem {
  return {
    purpose: `Purpose for ${overrides.id}`,
    layers: ["system", "role"],
    requires: [],
    follows: null,
    side_effects: [],
    no_default: false,
    profile: {
      profile_id: "builtin-claude-code-opus",
      name: "claude-code/opus",
      runtime: "claude-code",
      model: "opus",
      effort: null,
    },
    layer: "builtin",
    problem: null,
    notes: [],
    compatible_profiles: [
      { profile_id: "builtin-claude-code-opus", name: "claude-code/opus", compatible: true, reasons: [] },
    ],
    overrides: { ...ZERO_OVERRIDES },
    ...overrides,
  };
}

function sampleList(): ModelUsesListResult {
  return {
    operator: true,
    uses: [
      makeUse({
        id: "manager",
        role: "manager",
        group: "conversation",
        requires: ["RESIDENT_SESSION"],
        layer: "system",
        overrides: { project: 0, task: 0, schedule: 0, manager: 2, conversation: 1 },
      }),
      makeUse({
        id: "manager.background",
        role: "manager",
        group: "conversation",
        requires: ["RESIDENT_SESSION"],
        follows: "manager",
        setting_scope: "use",
        layer: "system",
      }),
      makeUse({
        id: "manager.handoff",
        role: "manager",
        group: "conversation",
        requires: ["RESIDENT_SESSION"],
        follows: "previous_session",
        setting_scope: "follow",
        edit_reason: "requires_previous_session_author",
        layer: "system",
      }),
      makeUse({
        id: "planner",
        role: "planner",
        group: "task_execution",
        requires: ["RESIDENT_SESSION"],
        layer: "role",
        overrides: { project: 2, task: 3, schedule: 1, manager: 0, conversation: 0 },
      }),
      makeUse({
        id: "worker",
        role: "worker",
        group: "task_execution",
        side_effects: ["RUNNING_STEPS_KEEP_OLD"],
        layer: "role",
        profile: {
          profile_id: "prof-dsh-worker",
          name: "dsh/worker-fast",
          runtime: "dsh",
          model: "synthetic-dsh-model",
          effort: "off",
          engine_options: {
            dsh_plugins: [
              {
                id: "lint-plugin",
                name: "@example/lint",
                version: "1.2.3",
                fingerprint: "aaaaaaaaaaaa",
                config_sha256: "bbbbbbbbbbbb",
              },
              {
                id: "guard-plugin",
                name: "@example/guard",
                version: "2.0.1",
                fingerprint: "cccccccccccc",
                config_sha256: "dddddddddddd",
              },
            ],
          },
        },
        overrides: { project: 1, task: 4, schedule: 2, manager: 0, conversation: 0 },
      }),
      makeUse({
        id: "consult",
        role: "worker",
        group: "task_execution",
        requires: ["READ_ONLY_ENFORCED"],
        follows: "seat",
        setting_scope: "use",
        profile: null,
        layer: null,
        problem: null,
      }),
      makeUse({
        id: "gate",
        role: "planner",
        group: "task_execution",
        requires: ["RESIDENT_SESSION"],
        follows: "planner",
        setting_scope: "use",
        layer: "role",
      }),
      makeUse({
        id: "processor.subscription",
        role: "processor",
        group: "message_processing",
        requires: ["NO_TOOLS", "NOT_GATEWAY_TRANSLATED"],
        side_effects: ["INVALIDATES_SUBSCRIPTIONS"],
        profile: {
          profile_id: "prof-codex",
          name: "codex/gpt-5",
          runtime: "codex",
          model: "gpt-5",
          effort: "high",
        },
        layer: "system",
        problem: "the profile is incompatible with this use: runtime_lacks_no_tools, gateway_translated",
        compatible_profiles: [
          { profile_id: "builtin-claude-code-opus", name: "claude-code/opus", compatible: true, reasons: [] },
          {
            profile_id: "prof-codex",
            name: "codex/gpt-5",
            compatible: false,
            reasons: ["runtime_lacks_no_tools", "gateway_translated"],
          },
          {
            profile_id: "prof-disabled",
            name: "claude/disabled",
            compatible: false,
            reasons: ["provider_disabled", "api_key_missing", "price_blocks_cap"],
          },
        ],
      }),
      makeUse({
        id: "advisor",
        role: "advisor",
        group: "platform_feature",
        requires: ["NO_TOOLS", "NOT_GATEWAY_TRANSLATED"],
        layer: "builtin",
      }),
      makeUse({
        id: "advice_check",
        role: "advice_check",
        group: "platform_feature",
        requires: ["NO_TOOLS", "NOT_GATEWAY_TRANSLATED"],
        layer: "builtin",
      }),
      makeUse({
        id: "outbound_check",
        role: "outbound_check",
        group: "review_advice",
        requires: ["NO_TOOLS", "NOT_GATEWAY_TRANSLATED"],
        side_effects: ["OPERATOR_ONLY"],
        layer: "builtin",
      }),
      makeUse({
        id: "memory_retro",
        role: "memory_retro",
        group: "memory",
        requires: ["NO_TOOLS", "NOT_GATEWAY_TRANSLATED"],
        no_default: false,
        layer: "builtin",
        problem: null,
      }),
    ],
  };
}

/** A list result the operator identity receives: write controls stay enabled on load. */
function operatorList(uses: ModelUseItem[]): ModelUsesListResult {
  return { operator: true, uses };
}

/**
 * One list row per entry of the generated registry snapshot, so the structural test covers the real
 * registry: regenerating the fixture after a registry change changes this set and the coverage with it.
 */
function registryList(operator = true): ModelUsesListResult {
  return {
    operator,
    uses: MODEL_USE_REGISTRY.map((entry) => makeUse({
      id: entry.id,
      role: entry.role,
      group: entry.group,
      follows: entry.follows,
      setting_scope: entry.setting_scope,
      edit_reason: entry.id === "manager.handoff"
        ? "requires_previous_session_author"
        : entry.id === "background_model"
          ? "catalog_bound"
          : null,
    })),
  };
}

let host: HTMLDivElement | null = null;
let root: ReturnType<typeof createRoot> | null = null;

async function renderComponent(node: React.ReactNode) {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => { root!.render(node); });
  return host;
}

const originalScrollIntoView = Element.prototype.scrollIntoView;

afterEach(() => {
  if (root) {
    act(() => root!.unmount());
    root = null;
  }
  host?.remove();
  host = null;
  Element.prototype.scrollIntoView = originalScrollIntoView;
  vi.clearAllMocks();
});

describe("Settings → 模型使用", () => {
  it("registers the models Settings page and renders one selector per switchable use", async () => {
    expect(SETTINGS_PAGES.some((p) => p.id === "models" && p.label === "模型使用")).toBe(true);
    expect(isSettingsPage("models")).toBe(true);
    expect(settingsHref("models")).toBe("#settings/models");

    vi.mocked(fetchModelUses).mockResolvedValue(sampleList());
    const container = await renderComponent(<SettingsPage sub="models" />);
    expect(fetchModelUses).toHaveBeenCalledTimes(1);
    expect(container.querySelector("h1")?.textContent).toBe("Model Usage");

    // Every follows-free row in this fixture gets an editor; the registry-wide coverage lives below.
    const switchable = sampleList().uses.filter((item) => item.follows === null);
    expect(switchable).toHaveLength(8);
    expect(container.querySelectorAll("[data-profile-select]")).toHaveLength(8);
    for (const item of switchable) {
      const row = container.querySelector(`[data-model-use-id="${item.id}"]`)!;
      expect(row.querySelector("[data-profile-select]")).not.toBeNull();
    }
    // Derived rows link to their target instead of offering any write control.
    for (const id of ["manager.background", "manager.handoff", "consult", "gate"]) {
      const row = container.querySelector(`[data-model-use-id="${id}"]`)!;
      expect(row.querySelector("[data-profile-select]")).toBeNull();
      expect(row.querySelector("[data-reset]")).toBeNull();
    }
    // The section edits through selects and buttons only; no free-text form or textarea.
    expect(container.querySelectorAll("form, input:not([data-settings-filter-input]), textarea")).toHaveLength(0);
    // The operator-only row is marked statically for every viewer.
    expect(container.querySelector('[data-operator-only-notice="outbound_check"]')).not.toBeNull();
  });

  it("renders an editor for every switchable use in the generated registry snapshot", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(registryList());
    const container = await renderComponent(<ModelUsesSection />);

    const switchable = MODEL_USE_REGISTRY.filter((entry) => entry.follows === null);
    const derived = MODEL_USE_REGISTRY.filter((entry) => entry.follows !== null);
    expect(MODEL_USE_REGISTRY).toHaveLength(22);
    expect(switchable).toHaveLength(17);
    expect(derived).toHaveLength(5);

    // Every registry row is rendered exactly once.
    expect(container.querySelectorAll("[data-model-use-id]")).toHaveLength(MODEL_USE_REGISTRY.length);
    for (const entry of MODEL_USE_REGISTRY) {
      expect(container.querySelector(`[data-model-use-id="${entry.id}"]`)).not.toBeNull();
    }

    // Every switchable (follows-free) use gets exactly one editor selector.
    expect(container.querySelectorAll("[data-profile-select]")).toHaveLength(switchable.length);
    for (const entry of switchable) {
      const row = container.querySelector(`[data-model-use-id="${entry.id}"]`)!;
      expect(row.querySelector("[data-profile-select]")).not.toBeNull();
    }
    // Derived rows offer no write control; they follow another use.
    for (const entry of derived) {
      const row = container.querySelector(`[data-model-use-id="${entry.id}"]`)!;
      expect(row.querySelector("[data-profile-select]")).toBeNull();
      expect(row.querySelector("[data-reset]")).toBeNull();
    }
  });

  it("locks every write control on load when the list says the viewer is not the operator", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(registryList(false));
    const container = await renderComponent(<ModelUsesSection />);

    // The read-only notice is visible before any write attempt.
    expect(container.querySelector('[data-forbidden-notice="true"]')?.textContent).toContain("不是操作者");
    const controls = container.querySelectorAll<HTMLSelectElement | HTMLButtonElement>(
      "[data-profile-select], [data-reset]",
    );
    expect(controls.length).toBeGreaterThan(0);
    for (const control of controls) {
      expect(control.disabled).toBe(true);
    }
    // The list itself stays readable: every registry row is still on the page.
    expect(container.querySelectorAll("[data-model-use-id]")).toHaveLength(MODEL_USE_REGISTRY.length);
  });

  it("marks the four processor rows as independently configurable with role fallback", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(registryList());
    const container = await renderComponent(<ModelUsesSection />);

    const processorIds = MODEL_USE_REGISTRY
      .filter((entry) => entry.id.startsWith("processor."))
      .map((entry) => entry.id);
    expect(processorIds).toHaveLength(4);
    for (const id of processorIds) {
      const note = container.querySelector(`[data-processor-scope-note="${id}"]`);
      expect(note?.textContent).toContain("支持独立固定");
    }
    expect(container.querySelectorAll("[data-processor-scope-note]")).toHaveLength(4);
    // Non-processor editors carry no such note.
    expect(container.querySelector('[data-model-use-id="worker"] [data-processor-scope-note]')).toBeNull();
  });

  it("renders background_model as a catalog-bound read-only row pointing to Providers", async () => {
    const bg = makeUse({
      id: "background_model",
      role: "manager",
      group: "conversation",
      follows: "active_profile_catalog",
      setting_scope: "follow",
      edit_reason: "catalog_bound",
      profile: {
        profile_id: "prof-main",
        name: "dsh/deepseek-flash",
        runtime: "dsh",
        model: "deepseek-flash",
        effort: null,
      },
      layer: "role",
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([bg]));
    const container = await renderComponent(<ModelUsesSection />);
    const row = container.querySelector('[data-model-use-id="background_model"]')!;
    expect(row.querySelector("[data-profile-select]")).toBeNull();
    expect(row.textContent).toContain("deepseek-flash");
    expect(row.textContent).toContain("catalog_bound");
    expect(row.querySelector(`a[href="${settingsHref("providers")}"]`)).not.toBeNull();
  });

  it("links each follows badge to its target row without changing the hash route", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(fetchModelUses).mockResolvedValue(sampleList());
    const container = await renderComponent(<ModelUsesSection />);
    const beforeHash = window.location.hash;

    const cases: Record<string, string> = {
      "manager.background": "manager",
      "manager.handoff": "manager",
      consult: "worker",
      gate: "planner",
    };
    for (const [rowId, target] of Object.entries(cases)) {
      const link = container.querySelector<HTMLButtonElement>(
        `[data-model-use-id="${rowId}"] [data-follows-link="${target}"]`,
      )!;
      expect(link).not.toBeNull();
      await act(async () => { link.click(); });
      expect(Element.prototype.scrollIntoView).toHaveBeenCalledWith({ block: "center" });
      expect(window.location.hash).toBe(beforeHash);
    }
  });

  it("shows a use's notes (a small max_turns that is also a request limit) and nothing for a use without", async () => {
    const note = "max_turns is 30 for the planner role: on DSH it limits the model requests of one turn to 30.";
    vi.mocked(fetchModelUses).mockResolvedValue({ operator: true, uses: [
      makeUse({ id: "planner", role: "planner", group: "task_execution", notes: [note] }),
      makeUse({ id: "worker", role: "worker", group: "task_execution" }),
    ] });
    const container = await renderComponent(<ModelUsesSection />);
    const notes = container.querySelectorAll("[data-use-notes]");
    expect(notes).toHaveLength(1);
    expect(notes[0].textContent).toContain(note);
  });

  it("groups all use points by group in stable order", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(sampleList());
    const container = await renderComponent(<ModelUsesSection />);
    const headings = [...container.querySelectorAll("section[data-model-use-group] h2")].map((el) => el.textContent);
    expect(headings).toEqual([
      expect.stringContaining("对话"),
      expect.stringContaining("任务执行"),
      expect.stringContaining("消息处理"),
      expect.stringContaining("平台功能"),
      expect.stringContaining("对外审查"),
      expect.stringContaining("记忆"),
    ]);
    const platformGroup = container.querySelector('section[data-model-use-group="platform_feature"]')!;
    expect(platformGroup.textContent).toContain("advisor");
    expect(platformGroup.textContent).toContain("advice_check");
    expect(platformGroup.textContent).toContain("全局缺省 Agent Profile");
    expect(platformGroup.querySelector('a[data-platform-feature-tasks-link="advisor"]')?.getAttribute("href")).toBe("#tasks");
    expect(platformGroup.querySelector('a[data-platform-feature-tasks-link="advice_check"]')?.getAttribute("href")).toBe("#tasks");
    const conversation = container.querySelector('section[data-model-use-group="conversation"]')!;
    expect(conversation.textContent).toContain("manager");
    expect(conversation.textContent).toContain("manager.background");
    expect(conversation.textContent).toContain("manager.handoff");
    const memory = container.querySelector('section[data-model-use-group="memory"]')!;
    expect(memory.textContent).toContain("memory_retro");
  });

  it("renders follows rows clearly, showing non-configurable note only for follow-scoped exceptions", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(sampleList());
    const container = await renderComponent(<ModelUsesSection />);

    const bg = container.querySelector('[data-model-use-id="manager.background"]')!;
    expect(bg.textContent).toContain("跟随 管家");
    expect(bg.textContent).not.toContain("不可单独配置");

    const handoff = container.querySelector('[data-model-use-id="manager.handoff"]')!;
    expect(handoff.textContent).toContain("跟随 旧会话");
    expect(handoff.textContent).toContain("requires_previous_session_author");

    const consult = container.querySelector('[data-model-use-id="consult"]')!;
    expect(consult.textContent).toContain("跟随 执行者 / 评审者座位");
    expect(consult.textContent).toContain("两者当前配置不同");
    expect(consult.textContent).not.toContain("不可单独配置");

    const gate = container.querySelector('[data-model-use-id="gate"]')!;
    expect(gate.textContent).toContain("跟随 规划者");
    expect(gate.textContent).not.toContain("不可单独配置");
  });

  it("shows DSH engine_options.dsh_plugins names/versions, unreadable marker, and reasoning off effort", async () => {
    const data = sampleList();
    data.uses.push(makeUse({
      id: "explorer",
      role: "explorer",
      group: "task_execution",
      layer: "role",
      profile: {
        profile_id: "prof-bad-opts",
        name: "dsh/damaged",
        runtime: "dsh",
        model: "synthetic-dsh-model",
        effort: null,
        engine_options: {
          dsh_plugins: [],
          unreadable: "the stored engine options cannot be read",
        },
      },
    }));
    vi.mocked(fetchModelUses).mockResolvedValue(data);
    const container = await renderComponent(<ModelUsesSection />);

    const worker = container.querySelector('[data-model-use-id="worker"]')!;
    expect(worker.textContent).toContain("dsh/worker-fast");
    expect(worker.textContent).toContain("dsh");
    expect(worker.textContent).toContain("synthetic-dsh-model");
    expect(worker.textContent).toContain("推理关闭 (off)");
    expect(worker.textContent).toContain("DSH 插件");
    expect(worker.textContent).toContain("@example/lint@1.2.3");
    expect(worker.textContent).toContain("@example/guard@2.0.1");
    expect(worker.querySelector('a[href="#settings/profiles/prof-dsh-worker"]')).not.toBeNull();

    const explorer = container.querySelector('[data-model-use-id="explorer"]')!;
    expect(explorer.textContent).toContain("引擎选项无法读取");
  });

  it("shows the fallback chain with its runtimes and flags a chain that crosses runtimes", async () => {
    const data = sampleList();
    data.uses.push(makeUse({
      id: "reviewer",
      role: "reviewer",
      group: "task_execution",
      layer: "role",
      fallback: {
        chain: [{ profile_id: "prof-claude", name: "claude-code/opus", runtime: "claude-code", provider_id: "prov-sub", provider: "Claude subscription" }],
        cross_runtime: true,
        code: "cross_runtime_fallback",
      },
    }));
    vi.mocked(fetchModelUses).mockResolvedValue(data);
    const container = await renderComponent(<ModelUsesSection />);

    const reviewer = container.querySelector('[data-model-use-id="reviewer"]')!;
    expect(reviewer.textContent).toContain("失败时回落");
    expect(reviewer.textContent).toContain("claude-code/opus（claude-code · Claude subscription）");
    expect(reviewer.textContent).toContain("cross_runtime_fallback");
    expect(reviewer.textContent).toContain("开关：allow");
    expect(reviewer.textContent).not.toContain("将被拒绝");
    // A use with no fallback shows no chain.
    const planner = container.querySelector('[data-model-use-id="planner"]')!;
    expect(planner.querySelector('[data-fallback-chain="planner"]')).toBeNull();
  });

  it("shows the switch and says a crossing chain will be refused when the switch is refuse", async () => {
    const data = { ...sampleList(), cross_runtime_fallback: "refuse" as const };
    data.uses.push(makeUse({
      id: "reviewer",
      role: "reviewer",
      group: "task_execution",
      layer: "role",
      fallback: {
        chain: [{ profile_id: "prof-b", name: "dsh/b", runtime: "dsh", provider_id: "prov-b", provider: "Other account" }],
        cross_runtime: true,
        code: "cross_runtime_fallback",
      },
    }));
    vi.mocked(fetchModelUses).mockResolvedValue(data);
    const container = await renderComponent(<ModelUsesSection />);
    const reviewer = container.querySelector('[data-model-use-id="reviewer"]')!;
    expect(reviewer.textContent).toContain("开关：refuse");
    expect(reviewer.textContent).toContain("将被拒绝");
  });

  it("shows incompatible row problem inline and expands incompatible profiles with typed reason labels", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(sampleList());
    const container = await renderComponent(<ModelUsesSection />);

    // Top summary does not hide failures
    expect(container.textContent).toContain("1 处当前不可运行或未配置");

    const proc = container.querySelector('[data-model-use-id="processor.subscription"]')!;
    expect(proc.textContent).toContain("不可运行");
    expect(proc.textContent).toContain("runtime_lacks_no_tools");

    const toggle = proc.querySelector<HTMLButtonElement>('button[data-toggle="compatibility"]')!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toContain("2 个不兼容");

    await act(async () => { toggle.click(); });
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const panel = proc.querySelector('[data-panel="compatibility"]')!;
    expect(panel.textContent).toContain("claude-code/opus");
    expect(panel.textContent).toContain("codex/gpt-5");
    expect(panel.textContent).toContain("运行时不支持无工具模式");
    expect(panel.textContent).toContain("不支持经本地网关翻译的 Profile");
    expect(panel.textContent).toContain("Provider 已停用");
    expect(panel.textContent).toContain("Provider 未配置 API Key");
    expect(panel.textContent).toContain("模型缺少完整价格，无法执行费用上限");
  });

  it("translates all incompatibility reason codes and problem codes", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue({
      operator: true,
      uses: [
        makeUse({
          id: "task_manager",
          role: "task_manager",
          group: "task_execution",
          requires: ["CLAUDE_CODE_SANDBOX"],
          problem: "api_key_missing",
          compatible_profiles: [
            {
              profile_id: "p-all",
              name: "all-reasons",
              compatible: false,
              reasons: [
                "not_claude_code",
                "sandbox_required_runtime_unsupported",
                "read_only_not_enforced",
                "runtime_lacks_resident_session",
                "runtime_excludes_role",
                "runtime_lacks_role_capabilities",
                "runtime_unknown",
                "binding_invalid",
                "restricted_sessions_unsupported",
                "consult_fork_unsupported",
                "side_run_unsupported",
              ],
            },
          ],
        }),
        makeUse({
          id: "consult",
          role: "worker",
          group: "task_execution",
          follows: "seat",
          layer: null,
          problem: null,
        }),
      ],
    });
    const container = await renderComponent(<ModelUsesSection />);
    const tm = container.querySelector('[data-model-use-id="task_manager"]')!;
    expect(tm.textContent).toContain("Provider 未配置 API Key（api_key_missing）");
    await act(async () => {
      tm.querySelector<HTMLButtonElement>('button[data-toggle="compatibility"]')!.click();
    });
    const panel = tm.querySelector('[data-panel="compatibility"]')!;
    expect(panel.textContent).toContain("仅支持 Claude Code 运行时");
    expect(panel.textContent).toContain("运行时无法强制只读");
    expect(panel.textContent).toContain("运行时不支持常驻会话");
    expect(panel.textContent).toContain("运行时不支持该角色");
    expect(panel.textContent).toContain("运行时缺少该角色所需能力");
    expect(panel.textContent).toContain("未知运行时");
    expect(panel.textContent).toContain("Profile 绑定配置无效");
    expect(panel.textContent).toContain("运行时不支持受限会话（仅平台工具）");

    const consult = container.querySelector('[data-model-use-id="consult"]')!;
    expect(consult.textContent).toContain("跟随座位（来源不同）");
  });

  it("labels the conditional platform-tools requirement and restricted-session problem code", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue({
      operator: true,
      uses: [
        makeUse({
          id: "manager",
          role: "manager",
          group: "conversation",
          requires: ["RESIDENT_SESSION", "PLATFORM_TOOLS"],
          problem: "the profile is incompatible with this use: restricted_sessions_unsupported",
        }),
      ],
    });
    const container = await renderComponent(<ModelUsesSection />);
    const row = container.querySelector('[data-model-use-id="manager"]')!;
    expect(row.textContent).toContain("需平台工具模式");
    expect(row.textContent).toContain("运行时不支持受限会话（仅平台工具）");
    expect(row.textContent).toContain("restricted_sessions_unsupported");
  });

  it("expands N other overrides with links to the existing layer pages", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(sampleList());
    const container = await renderComponent(<ModelUsesSection />);

    // manager has manager: 2, conversation: 1 => total 3
    const manager = container.querySelector('[data-model-use-id="manager"]')!;
    const managerToggle = manager.querySelector<HTMLButtonElement>('button[data-toggle="overrides"]')!;
    expect(managerToggle.textContent).toContain("另有 3 处覆盖");
    expect(managerToggle.getAttribute("aria-expanded")).toBe("false");

    await act(async () => { managerToggle.click(); });
    expect(managerToggle.getAttribute("aria-expanded")).toBe("true");
    const managerPanel = manager.querySelector('[data-panel="overrides"]')!;
    expect(managerPanel.querySelector('a[href="#settings/managers"]')?.textContent).toContain("2");
    expect(managerPanel.querySelector('a[href="#work/manager"]')?.textContent).toContain("1");

    // planner has project: 2, task: 3, schedule: 1 => total 6
    const planner = container.querySelector('[data-model-use-id="planner"]')!;
    const plannerToggle = planner.querySelector<HTMLButtonElement>('button[data-toggle="overrides"]')!;
    expect(plannerToggle.textContent).toContain("另有 6 处覆盖");
    await act(async () => { plannerToggle.click(); });
    const plannerPanel = planner.querySelector('[data-panel="overrides"]')!;
    expect(plannerPanel.querySelector('a[href="#settings/profiles"]')?.textContent).toContain("2");
    expect(plannerPanel.querySelector('a[href="#tasks"]')?.textContent).toContain("3");
    expect(plannerPanel.querySelector('a[href="#schedules"]')?.textContent).toContain("1");

    // outbound_check has 0 overrides => no expand button
    const outbound = container.querySelector('[data-model-use-id="outbound_check"]')!;
    expect(outbound.querySelector('button[data-toggle="overrides"]')).toBeNull();
  });

  it("renders a prominent unconfigured warning for no_default uses when unconfigured, and clears it when configured", async () => {
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([
      makeUse({
        id: "synthetic.no_default",
        role: "memory_retro",
        group: "memory",
        no_default: true,
        layer: "builtin",
        problem: "synthetic.no_default requires an explicit profile",
      }),
    ]));
    const container = await renderComponent(<ModelUsesSection />);

    const row = container.querySelector('[data-model-use-id="synthetic.no_default"]')!;
    const warning = row.querySelector('[data-unconfigured-warning="true"]')!;
    expect(warning).not.toBeNull();
    expect(warning.textContent).toContain("未配置，不会运行");
    expect(warning.textContent).toContain("synthetic.no_default requires an explicit profile");

    // Now test configured synthetic no_default use on role layer with no problem
    act(() => root!.unmount());
    root = null;
    host?.remove();
    host = null;

    vi.mocked(fetchModelUses).mockResolvedValue({
      operator: true,
      uses: [
        makeUse({
          id: "synthetic.no_default",
          role: "memory_retro",
          group: "memory",
          no_default: true,
          layer: "role",
          problem: null,
        }),
      ],
    });
    const configured = await renderComponent(<ModelUsesSection />);
    const configuredRow = configured.querySelector('[data-model-use-id="synthetic.no_default"]')!;
    expect(configuredRow.querySelector('[data-unconfigured-warning="true"]')).toBeNull();
    expect(configuredRow.textContent).toContain("静态检查通过");
  });

  it("shows reset on use-scoped processor rows only when override_profile_id is pinned", async () => {
    const inheritedProcessor = writeableUse({
      id: "processor.subscription",
      role: "processor",
      group: "message_processing",
      setting_scope: "use",
      layer: "role",
      override_profile_id: null,
    });
    const pinnedProcessor = writeableUse({
      id: "processor.extraction",
      role: "processor",
      group: "message_processing",
      setting_scope: "use",
      layer: null,
      override_profile_id: "prof-other",
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([inheritedProcessor, pinnedProcessor]));
    const container = await renderComponent(<ModelUsesSection />);

    expect(container.querySelector('[data-reset="processor.subscription"]')).toBeNull();
    expect(container.querySelector('[data-reset="processor.extraction"]')).not.toBeNull();
  });

  it("shows error state and retries fetchModelUses when clicking retry", async () => {
    vi.mocked(fetchModelUses)
      .mockRejectedValueOnce(new Error("Server unavailable"))
      .mockResolvedValueOnce(operatorList([]));
    const container = await renderComponent(<ModelUsesSection />);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Server unavailable");

    const retry = container.querySelector<HTMLButtonElement>("button")!;
    await act(async () => { retry.click(); });
    expect(fetchModelUses).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("未找到任何模型使用点");
  });

  function writeableUse(overrides: Partial<ModelUseItem> & Pick<ModelUseItem, "id" | "role" | "group">): ModelUseItem {
    return makeUse({
      layer: "role",
      compatible_profiles: [
        { profile_id: "prof-current", name: "current profile", compatible: true, reasons: [] },
        { profile_id: "prof-other", name: "other profile", compatible: true, reasons: [] },
        {
          profile_id: "prof-bad",
          name: "bad profile",
          compatible: false,
          reasons: ["runtime_lacks_no_tools", "gateway_translated"],
        },
      ],
      ...overrides,
    });
  }

  function writeResult(use: ModelUseItem, overrides: Partial<ModelUseWriteResult> = {}): ModelUseWriteResult {
    return { use_id: use.id, status: "applied", affected_subscriptions: 0, use, ...overrides };
  }

  function changeSelect(select: HTMLSelectElement, value: string) {
    return act(async () => {
      select.value = value;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }

  it("switches a use through model_uses.set and reads the list back", async () => {
    const worker = writeableUse({ id: "worker", role: "worker", group: "task_execution" });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([worker]));
    vi.mocked(setModelUse).mockResolvedValue(writeResult(worker));
    const container = await renderComponent(<ModelUsesSection />);

    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="worker"]')!;
    await changeSelect(select, "prof-other");
    expect(setModelUse).toHaveBeenCalledWith("worker", "prof-other", false);
    // The section re-reads model_uses.list after the applied write.
    expect(fetchModelUses).toHaveBeenCalledTimes(2);
  });

  it("keeps incompatible profiles as disabled options carrying the typed reason labels", async () => {
    const processor = writeableUse({
      id: "processor.subscription",
      role: "processor",
      group: "message_processing",
      profile: {
        profile_id: "prof-current",
        name: "current profile",
        runtime: "claude-code",
        model: "opus",
        effort: null,
      },
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([processor]));
    const container = await renderComponent(<ModelUsesSection />);

    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="processor.subscription"]')!;
    const bad = [...select.options].find((option) => option.value === "prof-bad")!;
    expect(bad.disabled).toBe(true);
    expect(bad.textContent).toContain("运行时不支持无工具模式");
    expect(bad.textContent).toContain("不支持经本地网关翻译的 Profile");
    const good = [...select.options].find((option) => option.value === "prof-other")!;
    expect(good.disabled).toBe(false);
  });

  it("shows why a DSH runner profile cannot be selected for Explorer", async () => {
    const explorer = writeableUse({
      id: "explorer",
      role: "explorer",
      group: "task_execution",
      compatible_profiles: [
        { profile_id: "cli", name: "CLI profile", compatible: true, reasons: [] },
        { profile_id: "runner", name: "DSH runner profile", compatible: false,
          reasons: ["runtime_lacks_cli_command"] },
      ],
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([explorer]));
    const container = await renderComponent(<ModelUsesSection />);
    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="explorer"]')!;
    const runner = [...select.options].find((option) => option.value === "runner")!;
    expect(runner.disabled).toBe(true);
    expect(runner.textContent).toContain("CLI 启动命令");
  });

  it("shows the acknowledgement step for an invalidating write and re-sends with the flag", async () => {
    const processor = writeableUse({
      id: "processor.subscription",
      role: "processor",
      group: "message_processing",
      side_effects: ["INVALIDATES_SUBSCRIPTIONS"],
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([processor]));
    vi.mocked(setModelUse)
      .mockResolvedValueOnce(writeResult(processor, {
        status: "needs_acknowledgement",
        affected_subscriptions: 2,
      }))
      .mockResolvedValueOnce(writeResult(processor));
    const container = await renderComponent(<ModelUsesSection />);

    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="processor.subscription"]')!;
    await changeSelect(select, "prof-other");
    expect(setModelUse).toHaveBeenCalledTimes(1);
    const panel = container.querySelector('[data-ack-panel="processor.subscription"]')!;
    expect(panel.textContent).toContain("2 个已确认订阅失效");
    expect(fetchModelUses).toHaveBeenCalledTimes(1);

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-ack-confirm="processor.subscription"]')!.click();
    });
    expect(setModelUse).toHaveBeenLastCalledWith("processor.subscription", "prof-other", true);
    expect(container.querySelector('[data-ack-panel="processor.subscription"]')).toBeNull();
    expect(fetchModelUses).toHaveBeenCalledTimes(2);
  });

  it("cancels the acknowledgement without writing and leaves the selector usable", async () => {
    const processor = writeableUse({
      id: "processor.subscription",
      role: "processor",
      group: "message_processing",
      side_effects: ["INVALIDATES_SUBSCRIPTIONS"],
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([processor]));
    vi.mocked(setModelUse).mockResolvedValue(writeResult(processor, {
      status: "needs_acknowledgement",
      affected_subscriptions: 1,
    }));
    const container = await renderComponent(<ModelUsesSection />);

    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="processor.subscription"]')!;
    await changeSelect(select, "prof-other");
    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-ack-cancel="processor.subscription"]')!.click();
    });
    expect(setModelUse).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[data-ack-panel="processor.subscription"]')).toBeNull();
    expect(fetchModelUses).toHaveBeenCalledTimes(1);
    expect(select.disabled).toBe(false);
  });

  it("offers reset only for a role-layer choice and clears it through model_uses.clear", async () => {
    const worker = writeableUse({ id: "worker", role: "worker", group: "task_execution" });
    const manager = writeableUse({
      id: "manager",
      role: "manager",
      group: "conversation",
      layer: "system",
      profile: {
        profile_id: "prof-current",
        name: "current profile",
        runtime: "claude-code",
        model: "opus",
        effort: null,
      },
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([worker, manager]));
    vi.mocked(clearModelUse).mockResolvedValue(writeResult(worker));
    const container = await renderComponent(<ModelUsesSection />);

    expect(container.querySelector('[data-reset="worker"]')).not.toBeNull();
    expect(container.querySelector('[data-reset="manager"]')).toBeNull();

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-reset="worker"]')!.click();
    });
    expect(clearModelUse).toHaveBeenCalledWith("worker", false);
    expect(fetchModelUses).toHaveBeenCalledTimes(2);
  });

  it("asks for acknowledgement on a reset that invalidates confirmed subscriptions", async () => {
    const processor = writeableUse({
      id: "processor.subscription",
      role: "processor",
      group: "message_processing",
      side_effects: ["INVALIDATES_SUBSCRIPTIONS"],
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([processor]));
    vi.mocked(clearModelUse)
      .mockResolvedValueOnce(writeResult(processor, {
        status: "needs_acknowledgement",
        affected_subscriptions: 3,
      }))
      .mockResolvedValueOnce(writeResult(processor));
    const container = await renderComponent(<ModelUsesSection />);

    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-reset="processor.subscription"]')!.click();
    });
    expect(clearModelUse).toHaveBeenLastCalledWith("processor.subscription", false);
    expect(container.querySelector('[data-ack-panel="processor.subscription"]')).not.toBeNull();
    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-ack-confirm="processor.subscription"]')!.click();
    });
    expect(clearModelUse).toHaveBeenLastCalledWith("processor.subscription", true);
  });

  it("locks every write control and shows the notice when the API answers 403 operator_only", async () => {
    const worker = writeableUse({ id: "worker", role: "worker", group: "task_execution" });
    const outbound = writeableUse({
      id: "outbound_check",
      role: "outbound_check",
      group: "review_advice",
      side_effects: ["OPERATOR_ONLY"],
    });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([worker, outbound]));
    vi.mocked(setModelUse).mockRejectedValue(
      new V1Error(403, "forbidden", "outbound_check settings require operator identity", { reason: "operator_only" }),
    );
    const container = await renderComponent(<ModelUsesSection />);
    expect(container.querySelector('[data-forbidden-notice="true"]')).toBeNull();

    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="outbound_check"]')!;
    await changeSelect(select, "prof-other");
    expect(container.querySelector('[data-forbidden-notice="true"]')?.textContent).toContain("不是操作者");
    expect(container.querySelector('[data-write-error="outbound_check"]')?.textContent)
      .toContain("require operator identity");
    for (const element of container.querySelectorAll<HTMLSelectElement | HTMLButtonElement>(
      "[data-profile-select], [data-reset]",
    )) {
      expect(element.disabled).toBe(true);
    }
  });

  it("shows a non-forbidden write error inline without locking the other rows", async () => {
    const worker = writeableUse({ id: "worker", role: "worker", group: "task_execution" });
    vi.mocked(fetchModelUses).mockResolvedValue(operatorList([worker]));
    vi.mocked(setModelUse).mockRejectedValue(
      new V1Error(400, "invalid", "Agent Profile 'prof-other' cannot run worker", { reason: "incompatible_profile" }),
    );
    const container = await renderComponent(<ModelUsesSection />);

    const select = container.querySelector<HTMLSelectElement>('[data-profile-select="worker"]')!;
    await changeSelect(select, "prof-other");
    expect(container.querySelector('[data-write-error="worker"]')?.textContent).toContain("cannot run worker");
    expect(container.querySelector('[data-forbidden-notice="true"]')).toBeNull();
    expect(select.disabled).toBe(false);
  });
});
