// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RolesSection } from "@/components/role-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const emptyValues = {
  harness_prompt: null,
  boundaries: null,
  profile_id: null,
  env: [],
  run_budget_usd: null,
  max_concurrency: null,
};

function makeEffective(profileId = "builtin", source: "builtin" | "system" | "role" = "builtin") {
  return {
    harness_prompt: { value: "", source: "builtin" },
    env: [],
    profile: {
      value: { profile_id: profileId, name: profileId, model: "m", effort: null, runtime: "codex", provider: "openai" },
      source,
    },
    run_budget_usd: { value: null, source: "builtin" },
    system_prompt_mode: "replace",
  };
}

const limits = {
  harness_max_chars: 20000,
  env_max_entries: 20,
  builtin_harness_prompt: "",
  builtin_boundaries: "",
  builtin_model: "m",
  builtin_profile: { profile_id: "builtin", name: "Built-in" },
  budget_max_usd: 100,
  concurrency_max: 64,
};

const configs = [
  { role: "manager", display_name: "Manager", enabled: true, system_prompt: "M", default_prompt: "M", timeout_seconds: 0, max_turns: 0 },
  { role: "planner", display_name: "Planner", enabled: true, system_prompt: "P", default_prompt: "P", timeout_seconds: 0, max_turns: 0 },
  { role: "worker", display_name: "Worker", enabled: true, system_prompt: "W", default_prompt: "W", timeout_seconds: 0, max_turns: 0 },
  { role: "explorer", display_name: "Explorer", enabled: true, system_prompt: "E", default_prompt: "E", timeout_seconds: 0, max_turns: 0 },
  { role: "processor", display_name: "Processor", enabled: true, system_prompt: "Pr", default_prompt: "Pr", timeout_seconds: 0, max_turns: 0 },
  { role: "memory_draft", display_name: "Memory Draft", enabled: true, system_prompt: "MD", default_prompt: "MD", timeout_seconds: 0, max_turns: 0 },
];

const codexProfile = {
  profile_id: "codex-default",
  name: "Codex Default",
  runtime_name: "Codex",
  runtime_type: "codex",
  effort: null,
  provider: { name: "OpenAI", enabled: true },
  model: { name: "gpt-5", protocol: "responses" },
  roles: ["manager", "planner", "worker", "reviewer"],
};

const SHARED_WARNING = {
  reason: "default_cannot_run_uses",
  message: "Shared defaults saved, but this profile cannot run processor.subscription (runtime_lacks_no_tools).",
  fixes: ["Choose a separate Agent Profile for Processor (with a runtime that supports no-tools runs) in Settings → Roles."],
};

let container: HTMLDivElement;
let root: Root;
let fetcher: ReturnType<typeof vi.fn>;

function makeSettings(systemSource: "builtin" | "system" = "builtin", systemProfileId = "builtin") {
  const sysState = { values: { ...emptyValues, profile_id: systemSource === "system" ? systemProfileId : null }, effective: makeEffective(systemProfileId, systemSource) };
  return {
    limits,
    system: sysState,
    roles: {
      manager: { values: emptyValues, effective: makeEffective(systemProfileId, systemSource) },
      planner: { values: emptyValues, effective: makeEffective(systemProfileId, systemSource) },
      worker: { values: emptyValues, effective: makeEffective(systemProfileId, systemSource) },
      explorer: { values: emptyValues, effective: makeEffective("builtin", "builtin") },
      processor: { values: emptyValues, effective: makeEffective(systemProfileId, systemSource) },
      memory_draft: { values: emptyValues, effective: makeEffective("builtin", "builtin") },
    },
  };
}

beforeEach(() => {
  fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/registry/view")) {
      return Response.json({ status: "ok", result: { providers: [], profiles: [codexProfile] } });
    }
    if (url.endsWith("/roles/list")) {
      return Response.json({ status: "ok", result: { configs } });
    }
    if (url.endsWith("/agent_settings/update_system")) {
      return Response.json({
        status: "ok",
        result: { ...makeSettings("system", "codex-default"), warnings: [SHARED_WARNING] },
      });
    }
    return Response.json({ status: "ok", result: makeSettings() });
  });
  vi.stubGlobal("fetch", fetcher);
  Element.prototype.scrollIntoView = vi.fn();
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

describe("Settings → Roles: complete roles, accurate permissions, and non-Claude shared defaults", () => {
  it("exposes explorer and memory_draft with accurate permissions labels (not --dangerously-skip-permissions)", async () => {
    await act(async () => root.render(<RolesSection sub="" />));
    expect(container.querySelector("#roles-explorer-button")).not.toBeNull();
    expect(container.querySelector("#roles-memory_draft-button")).not.toBeNull();

    // Open Planner, Explorer, Memory Draft, and Worker and verify Permissions copy.
    for (const role of ["planner", "explorer", "memory_draft", "worker"]) {
      await act(async () => {
        container.querySelector<HTMLButtonElement>(`#roles-${role}-button`)!.click();
      });
    }
    const rowOf = (role: string) => {
      const btn = container.querySelector<HTMLButtonElement>(`#roles-${role}-button`)!;
      return btn.closest("div.rounded-lg") ?? btn.parentElement!.parentElement!;
    };
    const plannerRow = rowOf("planner");
    expect(plannerRow.textContent).toContain("Read-only orchestration");
    expect(plannerRow.textContent).not.toContain("--dangerously-skip-permissions");

    const explorerRow = rowOf("explorer");
    expect(explorerRow.textContent).toContain("Read-only local exploration");
    expect(explorerRow.textContent).not.toContain("--dangerously-skip-permissions");
    expect(explorerRow.textContent).toContain("built-in");

    const draftRow = rowOf("memory_draft");
    expect(draftRow.textContent).toContain("No tools");
    expect(draftRow.textContent).not.toContain("--dangerously-skip-permissions");

    const workerRow = rowOf("worker");
    expect(workerRow.textContent).toContain("--dangerously-skip-permissions");
  });

  it("saves a non-Claude Shared defaults profile and renders the non-blocking processor warning", async () => {
    await act(async () => root.render(<RolesSection sub="shared" />));
    await act(async () => {
      const select = container.querySelector<HTMLSelectElement>("#roles-system-profile")!;
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, "codex-default");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {
      container.querySelector("#roles-system-profile")!.closest("form")!
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    const warning = container.querySelector("[data-setting-warnings]") as HTMLElement;
    expect(warning).not.toBeNull();
    expect(warning.textContent).toContain("共享默认已保存，但无工具角色需单独配置");
    expect(warning.textContent).toContain("processor.subscription");
  });
});
