// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentProfileForm, AgentProfilesSection } from "@/components/agent-profiles";
import {
  DSH_PLUGIN_KEY_WARNING,
  DSH_PLUGIN_SANDBOX_WARNING,
  EMPTY_PLUGIN_CONFIG_SHA256,
  hasCustomPluginConfig,
  pluginEntryId,
  type DshPlugin,
} from "@/lib/api-dsh-plugins";
import type { AgentProfile, Model, Provider, Registry } from "@/lib/api";
import { resetSessionGuard } from "@/lib/session";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const FP_ALPHA = "1".repeat(64);
const FP_BETA = "2".repeat(64);
const FP_GAMMA = "3".repeat(64);

const PLUGINS: DshPlugin[] = [
  {
    name: "@synthetic/alpha",
    selected: FP_ALPHA,
    versions: [{
      fingerprint: FP_ALPHA, version: "1.2.0", tools: ["alpha_read"], config_keys: [],
      engines_dsh: "^0.2.2-rc.5", files: 3, registered_at: 1700000000,
    }],
  },
  {
    name: "@synthetic/beta",
    selected: FP_BETA,
    versions: [{
      fingerprint: FP_BETA, version: "2.0.1", tools: ["beta_check", "beta_run"], config_keys: [],
      engines_dsh: "^0.2.2-rc.5", files: 6, registered_at: 1700001000,
    }],
  },
  {
    name: "@synthetic/unselected",
    selected: null,
    versions: [{
      fingerprint: FP_GAMMA, version: "0.1.0", tools: [], config_keys: [],
      engines_dsh: "^0.2.2-rc.5", files: 2, registered_at: 1700002000,
    }],
  },
];

const PROVIDER: Provider = {
  provider_id: "prov-ds", name: "DeepSeek", vendor_type: "custom", auth: "api_key",
  oauth_runtime_type: null,
  endpoints: [{ protocol: "anthropic-messages", base_url: "https://example.invalid", use_runtime_default: false }],
  suggested_models: [], login: null, env: [], max_concurrency: null, api_key: null,
  builtin: false, enabled: true, endpoint_count: 1, model_count: 1, profile_count: 1,
  created_at: "", updated_at: "",
};

const MODEL: Model = {
  model_id: "model-ds", name: "deepseek-flash", protocol: "anthropic-messages",
  provider_id: "prov-ds", provider_name: "DeepSeek", provider_enabled: true,
  chat_dialect: null, effective_chat_dialect: null, context_window: null,
  input_usd_per_mtok: null, output_usd_per_mtok: null, cache_read_usd_per_mtok: null, cache_write_usd_per_mtok: null,
  efforts: null, background_model: null, catalog_order: 0, builtin: false, declared_free: false, profile_count: 1,
  endpoint: { protocol: "anthropic-messages", base_url: "https://example.invalid", use_runtime_default: false },
  prices: {} as Model["prices"], warnings: [], created_at: "", updated_at: "",
};

const DSH_PROFILE: AgentProfile = {
  profile_id: "prof-dsh-1",
  name: "dsh-worker",
  model_id: MODEL.model_id,
  model_path: "direct",
  model: { model_id: MODEL.model_id, name: MODEL.name, protocol: MODEL.protocol, provider_id: MODEL.provider_id },
  effort: null,
  agent_teams: false,
  web_search: true,
  custom_prompt: "",
  runtime_id: "rt-dsh",
  runtime_name: "dsh",
  runtime_type: "dsh",
  provider: { provider_id: PROVIDER.provider_id, name: PROVIDER.name, vendor_type: "custom", auth: "api_key", enabled: true },
  builtin: false,
  roles: ["worker"],
  used_by: { layers: [], task_count: 0, schedule_count: 0, allowed_in: [] },
  cost: { source: "runtime", equivalent: false, unpriced: [] },
  warnings: [],
  engine_options: { dsh_plugins: [] },
};

function makeRegistry(profiles: AgentProfile[] = [DSH_PROFILE]): Registry {
  return {
    runtime_types: [
      {
        type: "claude-code", label: "Claude Code", default_executable: "claude", runtime_id: "rt-claude-code",
        protocols: ["anthropic-messages"], translated_protocols: [], capabilities: [], roles: ["worker"],
        auth_kinds: ["api_key"], supported_models: null, in_process: false,
        can_replace_system_prompt: true, replace_system_prompt_refusal: null,
        replaces_prompt_without_tools: false, loads_operator_config: false, can_interrupt: true,
      },
      {
        type: "dsh", label: "DSH", default_executable: "dsh", runtime_id: "rt-dsh",
        protocols: ["anthropic-messages"], translated_protocols: [], capabilities: [], roles: ["worker"],
        auth_kinds: ["api_key"], supported_models: ["deepseek-flash"], in_process: false,
        can_replace_system_prompt: false, replace_system_prompt_refusal: "the DSH runtime cannot replace its default system prompt",
        replaces_prompt_without_tools: true, loads_operator_config: false, can_interrupt: false,
      },
    ],
    runtimes: [
      {
        runtime_id: "rt-claude-code", name: "claude-code", type: "claude-code", type_label: "Claude Code",
        executable: "", default_executable: "claude", path: "/usr/bin/claude", in_process: false,
        protocols: ["anthropic-messages"], auth_kinds: ["api_key"], version: "2.1.0",
        capabilities: [], roles: ["worker"], probed_at: null, probe_error: null, builtin: true, profile_count: 0,
      },
      {
        runtime_id: "rt-dsh", name: "dsh", type: "dsh", type_label: "DSH",
        executable: "", default_executable: "dsh", path: "/usr/bin/dsh", in_process: false,
        protocols: ["anthropic-messages"], auth_kinds: ["api_key"], version: "0.2.2-rc.5",
        capabilities: [], roles: ["worker"], probed_at: null, probe_error: null, builtin: true, profile_count: 1,
      },
    ],
    providers: [PROVIDER],
    models: [MODEL],
    profiles,
    vendor_types: [],
    prices: { as_of: "", sources: [], models: {} },
    limits: {
      api_formats: [{ family: "anthropic", label: "Anthropic", protocols: [{ protocol: "anthropic-messages", label: "Anthropic Messages" }] }],
      model_fields: [], name_max_chars: 100, models_max: 10, price_fields: [],
      protocols: ["anthropic-messages"], auth_kinds: ["api_key"], effort_levels: ["high"],
      role_capabilities: { manager: [], planner: [], worker: [], reviewer: [], processor: [], advisor: [], advice_check: [], leads_check: [], outbound_check: [], memory_retro: [] },
      secret_mask: "", provider_env_owned: [],
    },
  };
}

describe("DSH plugins on Agent Profile editor", () => {
  let container: HTMLDivElement;
  let root: Root;
  let registry: Registry;
  let availablePlugins: DshPlugin[];
  let requests: { url: string; body: Record<string, unknown> }[];
  let saveError: { status: number; code: string; message: string; field?: string; details?: Record<string, unknown> } | null;
  let pluginsListError: { status: number; code: string; message: string } | null;

  beforeEach(() => {
    resetSessionGuard();
    registry = makeRegistry();
    availablePlugins = structuredClone(PLUGINS);
    requests = [];
    saveError = null;
    pluginsListError = null;

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      requests.push({ url, body });

      if (url === "/api/v1/system/status") return Response.json({ status: "ok", result: { checks: [] } });
      if (url === "/api/v1/registry/view") return Response.json({ status: "ok", result: registry });
      if (url === "/api/v1/dsh_plugins/list") {
        if (pluginsListError) {
          return Response.json(
            { status: "error", error: { code: pluginsListError.code, message: pluginsListError.message } },
            { status: pluginsListError.status },
          );
        }
        return Response.json({ status: "ok", result: { plugins: structuredClone(availablePlugins), builtin_allowlist: [] } });
      }
      if (url === "/api/v1/profiles/create" || url === "/api/v1/profiles/update") {
        if (saveError) {
          return Response.json({
            status: "error",
            error: {
              code: saveError.code,
              message: saveError.message,
              ...(saveError.field ? { field: saveError.field } : {}),
              ...(saveError.details ? { details: saveError.details } : {}),
            },
          }, { status: saveError.status });
        }
        return Response.json({ status: "ok", result: { profile: DSH_PROFILE, warnings: [] } });
      }
      throw new Error(`unexpected ${url}`);
    }));

    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const show = async (profile: AgentProfile | null = DSH_PROFILE) => {
    await act(async () => root.render(<AgentProfileForm profile={profile} registry={registry} onDone={() => {}} />));
  };
  const submit = async () => {
    const form = container.querySelector("form")!;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
  };
  const checkbox = (name: string) => {
    const label = [...container.querySelectorAll("label")].find((item) => item.textContent?.includes(name));
    expect(label, `checkbox for ${name}`).toBeTruthy();
    return label!.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
  };

  it("hides the DSH plugin checklist and does not query dsh_plugins.list for non-DSH runtimes", async () => {
    const claudeProfile: AgentProfile = {
      ...DSH_PROFILE,
      runtime_id: "rt-claude-code",
      runtime_type: "claude-code",
      runtime_name: "Claude Code",
      agent_teams: true,
    };
    await show(claudeProfile);
    expect(container.textContent).not.toContain(DSH_PLUGIN_SANDBOX_WARNING);
    expect(container.textContent).not.toContain("在准入网关上线之前，插件还能读到这个 Profile 的模型 API key");
    expect(requests.some((r) => r.url === "/api/v1/dsh_plugins/list")).toBe(false);
  });

  it("renders the checklist with version, short fingerprint, experimental label, and both mandatory warnings for DSH", async () => {
    await show(DSH_PROFILE);
    expect(container.textContent).toContain("Experimental");
    expect(container.textContent).toContain("实验");
    expect(container.textContent).toContain(DSH_PLUGIN_SANDBOX_WARNING);
    expect(container.textContent).toContain(DSH_PLUGIN_KEY_WARNING);
    expect(container.textContent).toContain("@synthetic/alpha");
    expect(container.textContent).toContain("1.2.0");
    expect(container.textContent).toContain(FP_ALPHA.slice(0, 12));
    expect(container.textContent).toContain("@synthetic/beta");
    expect(container.textContent).toContain("2.0.1");
    expect(container.textContent).toContain(FP_BETA.slice(0, 12));
    expect(checkbox("@synthetic/unselected").disabled).toBe(true);
  });

  it("saves ticked plugins into engine_options.dsh_plugins with full 64-char fingerprints and sanitized ids", async () => {
    await show(DSH_PROFILE);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await act(async () => { checkbox("@synthetic/beta").click(); });
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall).toBeTruthy();
    expect(updateCall.body.fields).toMatchObject({
      engine_options: {
        dsh_plugins: [
          {
            id: "synthetic-alpha",
            name: "@synthetic/alpha",
            version: "1.2.0",
            fingerprint: FP_ALPHA,
            config: {},
          },
          {
            id: "synthetic-beta",
            name: "@synthetic/beta",
            version: "2.0.1",
            fingerprint: FP_BETA,
            config: {},
          },
        ],
      },
    });
  });

  it("omits engine_options when editing another field without changing plugin selection", async () => {
    const withAlpha: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{ id: "alpha", name: "@synthetic/alpha", version: "1.2.0", fingerprint: FP_ALPHA.slice(0, 12), config_sha256: "abc123456789" }],
      },
    };
    await show(withAlpha);
    expect(checkbox("@synthetic/alpha").checked).toBe(true);
    expect(checkbox("@synthetic/beta").checked).toBe(false);
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall.body.fields).not.toHaveProperty("engine_options");
  });

  it("sends empty dsh_plugins when unchecking the last saved plugin", async () => {
    const withAlpha: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{ id: "alpha", name: "@synthetic/alpha", version: "1.2.0", fingerprint: FP_ALPHA.slice(0, 12), config_sha256: "44136fa355b3" }],
      },
    };
    await show(withAlpha);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect((updateCall.body.fields as Record<string, unknown>).engine_options).toEqual({ dsh_plugins: [] });
  });

  it.each([
    [
      "non-Worker role",
      "Agent Profile 'dsh-worker' loads DSH plugins, which only a Worker may run: the planner would run with plugin code in its process",
    ],
    [
      "room on",
      "Agent Profile 'dsh-worker' loads DSH plugins, which run on the DSH sdk entry; that entry has no agent room, and this task has it on",
    ],
    [
      "switch off",
      "DSH plugins on an Agent Profile are experimental and off: an operator turns them on with the dsh_plugins switch first",
    ],
  ])("shows the server's typed %s refusal inline next to the checklist", async (_label, message) => {
    saveError = { status: 400, code: "invalid", field: "engine_options", message };
    await show(DSH_PROFILE);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();

    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    expect(section).toBeTruthy();
    const alert = section.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain(message);
  });

  it("shows bound plugins and experimental badge on AgentProfileRow", async () => {
    registry = makeRegistry([{
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{
          id: "synthetic-alpha",
          name: "@synthetic/alpha",
          version: "1.2.0",
          fingerprint: FP_ALPHA.slice(0, 12),
          config_sha256: "44136fa355b3",
        }],
      },
    }]);
    await act(async () => root.render(<AgentProfilesSection />));
    expect(container.textContent).toContain("@synthetic/alpha@1.2.0");
    expect(container.textContent).toContain(FP_ALPHA.slice(0, 12));
    expect(container.textContent).toContain("Experimental");
  });

  it("sends engine_options on create only when plugins are ticked", async () => {
    await show(null);
    const setField = async (label: string, value: string) => {
      const el = [...container.querySelectorAll("label")].find((item) => item.textContent === label)!;
      const control = document.getElementById(el.htmlFor) as HTMLInputElement | HTMLSelectElement;
      await act(async () => {
        if (control.tagName === "INPUT") {
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
          setter.call(control, value);
          control.dispatchEvent(new Event("input", { bubbles: true }));
        } else {
          control.value = value;
          control.dispatchEvent(new Event("change", { bubbles: true }));
        }
      });
    };
    await setField("Name *", "New DSH Worker");
    await setField("Model *", "deepseek-flash");
    await setField("Protocol *", "anthropic-messages");
    await setField("Provider *", "prov-ds");
    await setField("Runtime", "rt-dsh");

    await submit();
    const firstCreate = requests.filter((r) => r.url === "/api/v1/profiles/create")[0];
    expect(firstCreate.body).not.toHaveProperty("engine_options");

    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();
    const secondCreate = requests.filter((r) => r.url === "/api/v1/profiles/create")[1];
    expect(secondCreate.body.engine_options).toEqual({
      dsh_plugins: [{
        id: "synthetic-alpha",
        name: "@synthetic/alpha",
        version: "1.2.0",
        fingerprint: FP_ALPHA,
        config: {},
      }],
    });
  });

  it("keeps unsupported_runtime refusal visible inline after switching away from DSH", async () => {
    saveError = {
      status: 400,
      code: "invalid",
      field: "engine_options",
      message: "DSH plugins are supported only by the DSH runtime, not 'claude-code': remove the plugins or choose a DSH runtime",
    };
    await show(DSH_PROFILE);
    const runtimeLabel = [...container.querySelectorAll("label")].find((item) => item.textContent === "Runtime")!;
    const runtimeSelect = document.getElementById(runtimeLabel.htmlFor) as HTMLSelectElement;
    await act(async () => {
      runtimeSelect.value = "rt-claude-code";
      runtimeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await submit();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("DSH plugins are supported only by the DSH runtime");
  });

  it("shows unreadable engine_options inline and clears them on save", async () => {
    const damaged: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: { dsh_plugins: [], unreadable: "the stored engine options cannot be read" },
    };
    await show(damaged);
    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    expect(section.querySelector('[role="alert"]')?.textContent).toContain("the stored engine options cannot be read");
    await submit();
    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect((updateCall.body.fields as Record<string, unknown>).engine_options).toEqual({ dsh_plugins: [] });
  });

  it("derives valid unique non-reserved plugin entry ids", () => {
    const used = new Set<string>();
    expect(pluginEntryId("@synthetic/ro", used)).toBe("synthetic-ro");
    expect(pluginEntryId("@synthetic/ro", used)).toBe("synthetic-ro-2");
    expect(pluginEntryId("looper-dsh-guard", used)).toBe("p-looper-dsh-guard");
    expect(pluginEntryId("approval", used)).toBe("p-approval");
  });

  it("recognizes empty vs non-empty plugin config digests fail-closed", () => {
    expect(hasCustomPluginConfig(EMPTY_PLUGIN_CONFIG_SHA256)).toBe(false);
    expect(hasCustomPluginConfig("44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a")).toBe(false);
    expect(hasCustomPluginConfig("abc123456789")).toBe(true);
    expect(hasCustomPluginConfig("")).toBe(true);
    expect(hasCustomPluginConfig(undefined)).toBe(true);
    expect(hasCustomPluginConfig(null)).toBe(true);
  });

  it("refuses inline and points to CLI when adding a plugin would overwrite a retained plugin's non-empty CLI config", async () => {
    const withCustomConfig: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{
          id: "alpha",
          name: "@synthetic/alpha",
          version: "1.2.0",
          fingerprint: FP_ALPHA.slice(0, 12),
          config_sha256: "abc123456789",
        }],
      },
    };
    await show(withCustomConfig);
    await act(async () => { checkbox("@synthetic/beta").click(); });
    await submit();

    expect(requests.some((r) => r.url === "/api/v1/profiles/update")).toBe(false);
    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    const alert = section.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("@synthetic/alpha");
    expect(alert?.textContent).toContain("CLI");
  });

  it("refuses inline when removing another plugin would overwrite a retained plugin's non-empty CLI config", async () => {
    const withTwo: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [
          {
            id: "alpha",
            name: "@synthetic/alpha",
            version: "1.2.0",
            fingerprint: FP_ALPHA.slice(0, 12),
            config_sha256: "abc123456789",
          },
          {
            id: "beta",
            name: "@synthetic/beta",
            version: "2.0.1",
            fingerprint: FP_BETA.slice(0, 12),
            config_sha256: "44136fa355b3",
          },
        ],
      },
    };
    await show(withTwo);
    await act(async () => { checkbox("@synthetic/beta").click(); });
    await submit();

    expect(requests.some((r) => r.url === "/api/v1/profiles/update")).toBe(false);
    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    const alert = section.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("@synthetic/alpha");
    expect(alert?.textContent).toContain("CLI");
  });

  it("omits engine_options when unticking and re-ticking returns to the initial plugin set (preserves non-empty CLI config)", async () => {
    const withCustomConfig: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{
          id: "alpha",
          name: "@synthetic/alpha",
          version: "1.2.0",
          fingerprint: FP_ALPHA.slice(0, 12),
          config_sha256: "abc123456789",
        }],
      },
    };
    await show(withCustomConfig);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall).toBeTruthy();
    expect(updateCall.body.fields).not.toHaveProperty("engine_options");
  });

  it("allows explicitly removing a plugin that has a non-empty CLI config", async () => {
    const withCustomConfig: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{
          id: "alpha",
          name: "@synthetic/alpha",
          version: "1.2.0",
          fingerprint: FP_ALPHA.slice(0, 12),
          config_sha256: "abc123456789",
        }],
      },
    };
    await show(withCustomConfig);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall).toBeTruthy();
    expect((updateCall.body.fields as Record<string, unknown>).engine_options).toEqual({ dsh_plugins: [] });
  });

  it("sends empty dsh_plugins when unticking all plugins and switching from DSH to a non-DSH runtime", async () => {
    const withAlpha: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{
          id: "alpha",
          name: "@synthetic/alpha",
          version: "1.2.0",
          fingerprint: FP_ALPHA.slice(0, 12),
          config_sha256: "44136fa355b3",
        }],
      },
    };
    await show(withAlpha);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    const runtimeLabel = [...container.querySelectorAll("label")].find((item) => item.textContent === "Runtime")!;
    const runtimeSelect = document.getElementById(runtimeLabel.htmlFor) as HTMLSelectElement;
    await act(async () => {
      runtimeSelect.value = "rt-claude-code";
      runtimeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall).toBeTruthy();
    expect((updateCall.body.fields as Record<string, unknown>).engine_options).toEqual({ dsh_plugins: [] });
  });

  it("warns inline and clears dsh_plugins when switching a DSH Profile with plugins directly to a non-DSH runtime", async () => {
    const withAlpha: AgentProfile = {
      ...DSH_PROFILE,
      engine_options: {
        dsh_plugins: [{
          id: "alpha",
          name: "@synthetic/alpha",
          version: "1.2.0",
          fingerprint: FP_ALPHA.slice(0, 12),
          config_sha256: "44136fa355b3",
        }],
      },
    };
    await show(withAlpha);
    const runtimeLabel = [...container.querySelectorAll("label")].find((item) => item.textContent === "Runtime")!;
    const runtimeSelect = document.getElementById(runtimeLabel.htmlFor) as HTMLSelectElement;
    await act(async () => {
      runtimeSelect.value = "rt-claude-code";
      runtimeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    expect(container.textContent).toContain("@synthetic/alpha");
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall).toBeTruthy();
    expect((updateCall.body.fields as Record<string, unknown>).engine_options).toEqual({ dsh_plugins: [] });
  });

  it("shows unreadable engine_options inline on a non-DSH Profile and clears them on save", async () => {
    const damagedClaude: AgentProfile = {
      ...DSH_PROFILE,
      runtime_id: "rt-claude-code",
      runtime_type: "claude-code",
      runtime_name: "Claude Code",
      agent_teams: true,
      engine_options: { dsh_plugins: [], unreadable: "the stored engine options are not valid JSON" },
    };
    await show(damagedClaude);
    const alerts = [...container.querySelectorAll('[role="alert"]')];
    expect(alerts.some((el) => el.textContent?.includes("the stored engine options are not valid JSON"))).toBe(true);
    await submit();

    const updateCall = requests.find((r) => r.url === "/api/v1/profiles/update")!;
    expect(updateCall).toBeTruthy();
    expect((updateCall.body.fields as Record<string, unknown>).engine_options).toEqual({ dsh_plugins: [] });
  });

  it("routes typed refusals by details.reason even when field is omitted", async () => {
    saveError = {
      status: 400,
      code: "invalid",
      details: { reason: "room" },
      message: "Agent Profile cannot load plugins while agent room is on",
    };
    await show(DSH_PROFILE);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();

    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    expect(section.querySelector('[role="alert"]')?.textContent).toContain(
      "Agent Profile cannot load plugins while agent room is on",
    );
  });

  it("keeps non-engine_options errors (e.g. 409 duplicate name) out of the plugin checklist alert", async () => {
    saveError = {
      status: 409,
      code: "conflict",
      message: "an Agent Profile named 'dsh-worker' already exists",
    };
    await show(DSH_PROFILE);
    await act(async () => { checkbox("@synthetic/alpha").click(); });
    await submit();

    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    expect(section.querySelector('[role="alert"]')).toBeNull();
    const formAlerts = [...container.querySelectorAll('[role="alert"]')];
    expect(formAlerts.some((el) => el.textContent?.includes("already exists"))).toBe(true);
  });

  it("shows an inline alert in the checklist when dsh_plugins.list fails", async () => {
    pluginsListError = { status: 503, code: "unavailable", message: "plugin registry unreadable" };
    await show(DSH_PROFILE);

    const section = container.querySelector('[data-testid="dsh-plugins-editor"]')!;
    expect(section.querySelector('[role="alert"]')?.textContent).toContain("plugin registry unreadable");
  });
});
