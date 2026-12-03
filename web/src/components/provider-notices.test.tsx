// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProviderNotices, windowText } from "@/components/provider-notices";
import { RolesSection } from "@/components/role-settings";
import type { EffectiveSettings, LayerValues, ProviderNotice, SettingLimits } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const NOTICE: ProviderNotice = {
  kind: "processor_provider_change", provider_id: "prov-b", provider: "Other account", previous_provider: "Claude",
  schedule_id: "s-1", schedule_name: "Team digest", project_id: "p-1", max_events: 7, max_age_minutes: 95,
};

async function rendered(view: React.ReactElement) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(view));
  return { container, done: () => { act(() => root.unmount()); container.remove(); } };
}

describe("the provider-change notice", () => {
  it("states the configured count and window and the provider, as a status", async () => {
    const { container, done } = await rendered(<ProviderNotices notices={[NOTICE]} />);
    try {
      const status = container.querySelector("[role='status']")!;
      expect(status.getAttribute("role")).toBe("status");
      expect(container.querySelector("[role='alert']")).toBeNull();
      expect(status.textContent).toContain(
        "Team digest: the next run sends the pending messages (up to 7, from the last 1 hour 35 minutes) to Other account, billed by it.");
    } finally {
      done();
    }
  });

  it.each([undefined, []])("renders nothing without a notice (%j)", async (notices) => {
    const { container, done } = await rendered(<ProviderNotices notices={notices} />);
    try {
      expect(container.innerHTML).toBe("");
    } finally {
      done();
    }
  });

  it("counts the subscriptions the answer left out", async () => {
    const { container, done } = await rendered(<ProviderNotices notices={[NOTICE]} omitted={3} />);
    try {
      expect(container.textContent).toContain("3 more subscriptions");
    } finally {
      done();
    }
  });

  it.each([[5, "5 minutes"], [60, "1 hour"], [1440, "1 day"], [10080, "7 days"], [1500, "1 day 1 hour"]])(
    "writes a window of %i minutes as %s", (minutes, text) => expect(windowText(minutes)).toBe(text));
});

const VALUES: LayerValues = {
  harness_prompt: null, profile_id: null, env: [], run_budget_usd: null, max_concurrency: null, boundaries: null,
};
const LIMITS: SettingLimits = {
  harness_max_chars: 20000, env_max_entries: 20, builtin_harness_prompt: "", builtin_boundaries: "",
  builtin_model: "m", builtin_profile: { profile_id: "a", name: "a" }, budget_max_usd: 100, concurrency_max: 64,
};
const EFFECTIVE: EffectiveSettings = {
  harness_prompt: { value: "", source: "builtin" },
  profile: { value: { profile_id: "a", name: "a", model: "m", effort: null, runtime: "r", provider: "v" }, source: "builtin" },
  effort: { value: null, source: "builtin" }, env: [], run_budget_usd: { value: null, source: "builtin" },
  system_prompt_mode: "replace",
};
const profile = (id: string) => ({
  profile_id: id, name: id, effort: null, runtime_id: "rt", runtime_name: "Runtime", runtime_type: "claude-code",
  model_id: "m", model: { model_id: "m", name: "Model", provider_id: "v", protocol: "anthropic-messages" },
  provider: { provider_id: "v", name: "Account", vendor_type: "claude-subscription", auth: "oauth", enabled: true },
  roles: ["manager", "planner", "worker", "reviewer", "processor"],
});
const STATE = { values: VALUES, effective: EFFECTIVE };

function serve(answer: Record<string, unknown>) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const managed = { source: "/managed/settings.json", events: [], readable: true };
    const result = url.startsWith("/api/v1/processor_settings/") ? { refuse_with_managed_hooks: false, managed_hooks: managed }
      : url === "/api/v1/registry/view" ? { profiles: [profile("a"), profile("b")], runtime_types: [], runtimes: [], providers: [], models: [] }
      : url === "/api/v1/allowed_profiles/get" ? { profiles: [], choosable: [] }
      : url.endsWith("/roles/list") ? { configs: [{ role: "processor", display_name: "Processor", enabled: true, system_prompt: "", default_prompt: "" }] }
      : url === "/api/v1/agent_settings/update_role" ? { limits: LIMITS, system: STATE, roles: { processor: STATE }, ...answer }
      : { limits: LIMITS, system: STATE, roles: { processor: STATE } };
    return Response.json({ status: "ok", result });
  }));
}

async function saveProfile(container: HTMLElement) {
  const select = container.querySelector<HTMLSelectElement>("#roles-processor-profile")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, "b");
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  const form = select.closest("form")!;
  await act(async () => { form.requestSubmit(); });
}

describe("the processor's role settings", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("show the notice a save of its profile returned", async () => {
    serve({ notices: [NOTICE] });
    const { container, done } = await rendered(<RolesSection sub="processor" />);
    try {
      await saveProfile(container);
      expect(container.querySelector("#roles-processor-panel [role='status'][aria-label='Provider change']")?.textContent)
        .toContain("up to 7, from the last 1 hour 35 minutes) to Other account");
    } finally {
      done();
    }
  });

  it("show none when the answer carries none", async () => {
    serve({});
    const { container, done } = await rendered(<RolesSection sub="processor" />);
    try {
      await saveProfile(container);
      expect(container.querySelector("[aria-label='Provider change']")).toBeNull();
    } finally {
      done();
    }
  });
});
