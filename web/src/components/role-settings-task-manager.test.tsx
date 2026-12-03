// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { RolesSection } from "@/components/role-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const values = { harness_prompt: null, boundaries: null, profile_id: null, env: [], run_budget_usd: null, max_concurrency: null };
const effective = {
  harness_prompt: { value: "", source: "builtin" }, env: [],
  profile: { value: { profile_id: "builtin", name: "claude-code/sonnet", model: "claude-sonnet-5-5", effort: null, runtime: "claude-code", provider: "claude" }, source: "builtin" },
  run_budget_usd: { value: null, source: "builtin" }, system_prompt_mode: "append",
};
const limits = {
  harness_max_chars: 20000, env_max_entries: 20, builtin_harness_prompt: "", builtin_boundaries: "",
  builtin_model: "m", builtin_profile: { profile_id: "shared", name: "Shared" }, budget_max_usd: 100, concurrency_max: 64,
};
// ``roles.list`` does not carry the task Manager: its launch reads none of a role configuration's fields.
const config = {
  role: "manager", display_name: "Manager", enabled: true, system_prompt: "Manage.",
  default_prompt: "Manage.", timeout_seconds: 0, max_turns: 1,
};
const state = { values, effective };
const settings = { limits, system: state, roles: { task_manager: state } };
const claude = {
  profile_id: "agent-claude-code-haiku-5-5", name: "claude-code/haiku", runtime_name: "Claude Code",
  runtime_type: "claude-code", effort: null, provider: { name: "Claude", enabled: true },
  model: { name: "Haiku", protocol: "anthropic-messages" }, roles: ["manager"],
};
const codex = {
  profile_id: "codex-profile", name: "codex/gpt", runtime_name: "Codex", runtime_type: "codex", effort: null,
  provider: { name: "OpenAI", enabled: true }, model: { name: "GPT", protocol: "openai-responses" }, roles: ["manager"],
};
let container: HTMLDivElement;
let root: Root;
let fetcher: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const result = url.endsWith("/registry/view") ? { providers: [], profiles: [claude, codex] }
      : url.endsWith("/roles/list") ? { configs: [config] }
      : settings;
    return Response.json({ status: "ok", result });
  });
  vi.stubGlobal("fetch", fetcher);
  Element.prototype.scrollIntoView = vi.fn();
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

it("saves a Claude Code profile and disables every other runtime", async () => {
  await act(async () => root.render(<RolesSection sub="task_manager" />));
  const row = container.querySelector("#roles-task_manager-button");
  expect(row?.getAttribute("aria-expanded")).toBe("true");
  expect(row?.textContent).toContain("built-in");
  expect(row?.textContent).not.toContain("shared");
  expect(container.textContent).toContain("使用本角色内置 Profile");
  expect(container.textContent).toContain("The shared defaults do not choose it.");
  const select = container.querySelector<HTMLSelectElement>("#role-task_manager-profile")!;
  expect(select.querySelector<HTMLOptionElement>('option[value="agent-claude-code-haiku-5-5"]')?.disabled).toBe(false);
  const refused = select.querySelector<HTMLOptionElement>('option[value="codex-profile"]')!;
  expect(refused.disabled).toBe(true);
  expect(refused.textContent).toContain("Task Manager");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, claude.profile_id);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await act(async () => select.closest("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  const saved = fetcher.mock.calls.find(([path]) => String(path).endsWith("/agent_settings/update_role"));
  expect(saved).toBeTruthy();
  expect(JSON.parse(String(saved?.[1]?.body))).toEqual({
    role: "task_manager", values: { profile_id: "agent-claude-code-haiku-5-5" },
  });
});

it("offers the task Manager only its profile layer, with no role configuration controls", async () => {
  await act(async () => root.render(<RolesSection sub="task_manager" />));
  const panel = container.querySelector("#roles-task_manager-button")!.closest("div")!.parentElement!;
  expect(container.querySelector("#role-task_manager-profile")).toBeTruthy();
  expect(panel.textContent).not.toContain("Role prompt and limits");
  expect(panel.textContent).not.toContain("Disabled");
  for (const text of ["Max Turns", "Timeout", "Display Name", "Reset to recommended"]) expect(panel.textContent).not.toContain(text);
  expect(panel.querySelector("[id^='role-config-']")).toBeNull();
  expect(fetcher.mock.calls.some(([path]) => String(path).includes("/roles/update"))).toBe(false);
});
