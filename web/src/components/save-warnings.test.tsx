// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LayerSettingsForm } from "@/components/layer-settings";
import { SaveWarningBanner } from "@/components/save-warnings";
import type { EffectiveSettings, LayerValues, SettingLimits } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const VALUES: LayerValues = {
  harness_prompt: null, profile_id: null, env: [], run_budget_usd: null, max_concurrency: null, boundaries: null,
};
const LIMITS: SettingLimits = {
  harness_max_chars: 20000, env_max_entries: 20, builtin_harness_prompt: "", builtin_boundaries: "",
  builtin_model: "m", builtin_profile: { profile_id: "p", name: "p" }, budget_max_usd: 100, concurrency_max: 64,
};
const EFFECTIVE: EffectiveSettings = {
  harness_prompt: { value: "", source: "builtin" },
  profile: { value: { profile_id: "p", name: "p", model: "m", effort: null, runtime: "r", provider: "v" }, source: "builtin" },
  effort: { value: null, source: "builtin" },
  env: [],
  run_budget_usd: { value: null, source: "builtin" },
  system_prompt_mode: "replace",
};

describe("SaveWarningBanner", () => {
  it("renders nothing without warnings and names every affected use id", () => {
    const empty = document.createElement("div");
    const root = createRoot(empty);
    act(() => root.render(<SaveWarningBanner warnings={[]} />));
    expect(empty.innerHTML).toBe("");
    act(() => root.unmount());

    const box = document.createElement("div");
    document.body.append(box);
    const root2 = createRoot(box);
    act(() => root2.render(
      <SaveWarningBanner warnings={[{ reason: "price_blocks_cap", use_ids: ["processor.run", "consult"] }]} />,
    ));
    expect(box.querySelector('[role="status"]')).not.toBeNull();
    expect(box.textContent).toContain("price_blocks_cap");
    expect(box.textContent).toContain("processor.run");
    expect(box.textContent).toContain("consult");
    act(() => root2.unmount());
    box.remove();
  });
});

describe("LayerSettingsForm's typed save warning", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("shows the warning a save answered with, without reverting the saved values", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: {
      profiles: [], runtime_types: [], runtimes: [], providers: [], models: [],
    } })));
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    try {
      await act(async () => root.render(
        <LayerSettingsForm idPrefix="t" layer="role" roles={["planner"]} values={VALUES} effective={EFFECTIVE}
          limits={LIMITS} onSave={async () => ({
            ...VALUES, system_prompt_mode: "append",
            save_warnings: [{ reason: "price_blocks_cap", use_ids: ["processor.run"] }],
          })} />,
      ));
      expect(container.querySelector('[role="status"]')).toBeNull();
      const field = container.querySelector<HTMLSelectElement>("#t-prompt-mode")!;
      await act(async () => {
        field.value = "append";
        field.dispatchEvent(new Event("change", { bubbles: true }));
      });
      await act(async () => container.querySelector("form")!.dispatchEvent(
        new Event("submit", { bubbles: true, cancelable: true })));
      const banner = container.querySelector('[role="status"]')!;
      expect(banner.textContent).toContain("processor.run");
      expect(field.value).toBe("append");
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });
});
