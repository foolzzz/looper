// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RolesSection } from "@/components/role-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const values = { harness_prompt: null, boundaries: null, profile_id: null, env: [], run_budget_usd: null, max_concurrency: null };
const effective = { harness_prompt: { value: "", source: "builtin" }, env: [],
  profile: { value: { profile_id: "builtin", name: "Built-in", model: "m", effort: null, runtime: "r", provider: "v" }, source: "builtin" },
  run_budget_usd: { value: null, source: "builtin" }, system_prompt_mode: "replace" };
const limits = { harness_max_chars: 20000, env_max_entries: 20, builtin_harness_prompt: "", builtin_boundaries: "",
  builtin_model: "m", builtin_profile: { profile_id: "shared", name: "Shared" }, budget_max_usd: 100, concurrency_max: 64 };
const config = { role: "manager", display_name: "Manager", enabled: true, system_prompt: "Run the house.",
  default_prompt: "Run the house.", timeout_seconds: 0, max_turns: 0 };
const state = { values, effective };
const baseSettings = { limits, system: state, roles: { manager: state } };
const profile = { profile_id: "classifier", name: "Classifier", runtime_name: "Runtime", runtime_type: "r", effort: null,
  provider: { name: "Account", enabled: true }, model: { name: "Model", protocol: "p" }, roles: ["manager"] };
const RESTRICTED_WARNING = {
  reason: "restricted_sessions_unsupported",
  message: "Restricted sessions can occur now, but this runtime does not declare the platform-tools launch mode.",
  fixes: ["Set the bot's operator id in Settings → Channels (My ID).",
          "Choose an Agent Profile whose runtime declares the platform-tools launch mode."],
};

let container: HTMLDivElement;
let root: Root;
let warnOnSave: boolean;
let fetcher: ReturnType<typeof vi.fn>;

beforeEach(() => {
  warnOnSave = true;
  fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/registry/view")) {
      return Response.json({ status: "ok", result: { providers: [], profiles: [profile] } });
    }
    if (url.endsWith("/roles/list")) return Response.json({ status: "ok", result: { configs: [config] } });
    if (url.endsWith("/agent_settings/update_role")) {
      const result = warnOnSave ? { ...baseSettings, warnings: [RESTRICTED_WARNING] } : baseSettings;
      return Response.json({ status: "ok", result });
    }
    return Response.json({ status: "ok", result: baseSettings });
  });
  vi.stubGlobal("fetch", fetcher);
  Element.prototype.scrollIntoView = vi.fn();
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => { act(() => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

async function render() { await act(async () => root.render(<RolesSection sub="manager" />)); }

describe("Settings → Roles: Manager restricted-session warnings", () => {
  it("shows the typed warning returned by a Manager role-layer save", async () => {
    await render();
    expect(container.querySelector("#roles-manager-button")?.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelector("[data-setting-warnings]")).toBeNull();

    await act(async () => {
      const select = container.querySelector<HTMLSelectElement>("#role-manager-profile")!;
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, "classifier");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () =>
      container.querySelector("#role-manager-profile")!.closest("form")!
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));

    const request = fetcher.mock.calls.find(([url]) => String(url).endsWith("/agent_settings/update_role"));
    expect(JSON.parse(String(request?.[1]?.body))).toEqual({ role: "manager", values: { profile_id: "classifier" } });
    const warning = container.querySelector("[data-setting-warnings]") as HTMLElement;
    expect(warning).not.toBeNull();
    expect(warning.textContent).toContain("运行时不支持受限会话（仅平台工具）");
    expect(warning.textContent).toContain(RESTRICTED_WARNING.message);
    expect(warning.querySelectorAll("li")).toHaveLength(2);
  });

  it("clears the warning when a later save returns none", async () => {
    await render();
    const pickAndSave = async () => {
      await act(async () => {
        const select = container.querySelector<HTMLSelectElement>("#role-manager-profile")!;
        Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, "classifier");
        select.dispatchEvent(new Event("change", { bubbles: true }));
      });
      await act(async () => container.querySelector("#role-manager-profile")!.closest("form")!
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    };
    await pickAndSave();
    expect(container.querySelector("[data-setting-warnings]")).not.toBeNull();

    warnOnSave = false;
    await pickAndSave();
    expect(container.querySelector("[data-setting-warnings]")).toBeNull();
  });
});
