// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { RolesSection } from "@/components/role-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const values = { harness_prompt: null, boundaries: null, profile_id: null, env: [], run_budget_usd: null, max_concurrency: null };
const effective = { harness_prompt: { value: "", source: "builtin" }, env: [],
  profile: { value: { profile_id: "builtin", name: "Built-in classifier", model: "m", effort: null, runtime: "r", provider: "v" }, source: "builtin" },
  run_budget_usd: { value: null, source: "builtin" }, system_prompt_mode: "replace" };
const limits = { harness_max_chars: 20000, env_max_entries: 20, builtin_harness_prompt: "", builtin_boundaries: "",
  builtin_model: "m", builtin_profile: { profile_id: "shared", name: "Shared" }, budget_max_usd: 100, concurrency_max: 64 };
const configs = ["manager", "planner", "worker", "reviewer", "explorer"].map((role) => ({
  role, display_name: role, enabled: true, system_prompt: "Do the work.", default_prompt: "Do the work.",
  timeout_seconds: 0, max_turns: 0 }));
const state = { values, effective };
const settings = { limits, system: state, roles: Object.fromEntries(configs.map((c) => [c.role, state])) };
let container: HTMLDivElement;
let root: Root;
let fetcher: ReturnType<typeof vi.fn>;
beforeEach(() => {
  fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const body = JSON.parse(String(init?.body ?? "{}"));
    const result = url.endsWith("/registry/view") ? { providers: [], profiles: [] }
      : url.endsWith("/roles/list") ? { configs }
      : url.endsWith("/roles/update") ? { ...configs.find((c) => c.role === body.role), ...body.fields }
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
async function render(role: string) { await act(async () => root.render(<RolesSection sub={role} />)); }

it.each(["manager", "planner", "worker", "reviewer"])("%s shows the default 10000 and what the limit does per runtime", async (role) => {
  await render(role);
  const input = container.querySelector<HTMLInputElement>('input[id$="-turns"]')!;
  expect(input.value).toBe("");
  expect(input.placeholder).toBe("default 10000");
  expect(input.max).toBe("100000");
  const help = container.querySelector("[data-max-turns-help]")!.textContent!;
  for (const text of ["Claude Code", "DSH, Pi and API", "model requests", "default is 10000", "the task does not fail", "next wake"]) {
    expect(help).toContain(text);
  }
});
it("a role without a request limit keeps its plain help", async () => {
  await render("explorer");
  expect(container.querySelector("[data-max-turns-help]")).toBeNull();
  expect(container.textContent).toContain("0 = unlimited");
  expect(container.querySelector<HTMLInputElement>('input[id$="-turns"]')!.placeholder).toBe("");
});
