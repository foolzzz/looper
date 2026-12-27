// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SmartRoutingSettingsSection } from "@/components/smart-routing-settings";

const mocks = vi.hoisted(() => ({
  fetchSmartRoutingConfig: vi.fn(),
  updateSmartRoutingConfig: vi.fn(),
  listRoutingCircuits: vi.fn(),
  resetRoutingCircuit: vi.fn(),
  fetchProfilesList: vi.fn(),
}));

vi.mock("@/lib/api-smart-routing", () => ({
  fetchSmartRoutingConfig: mocks.fetchSmartRoutingConfig,
  updateSmartRoutingConfig: mocks.updateSmartRoutingConfig,
  listRoutingCircuits: mocks.listRoutingCircuits,
  resetRoutingCircuit: mocks.resetRoutingCircuit,
}));

vi.mock("@/lib/api", () => ({
  fetchProfilesList: mocks.fetchProfilesList,
}));

vi.mock("@/lib/i18n", () => ({
  useLocale: () => ({
    locale: "en",
    setLocale: vi.fn(),
    tx: (_zh: string, en: string) => en,
  }),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement | null = null;
let root: ReturnType<typeof createRoot> | null = null;

afterEach(async () => {
  if (root) {
    await act(async () => {
      root?.unmount();
    });
    root = null;
  }
  host?.remove();
  host = null;
  vi.clearAllMocks();
});

async function mount() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => {
    root?.render(<SmartRoutingSettingsSection />);
  });
  return host;
}

const DEFAULT_CONFIG = {
  enabled: false,
  rollout_percent: 0,
  fast_profile_id: null,
  standard_profile_id: null,
  deep_profile_id: null,
  project_opt_in: {},
  phase_policy: {
    allow_fast_phases: ["read_code", "run_command", "boilerplate_edit", "status_lookup"],
    lock_deep_phases: ["plan_decompose", "diagnosis", "final_review", "security_or_migration"],
  },
  circuit_breaker: {
    enabled: true,
    window_days: 14,
    min_samples: 10,
    max_retry_rate_delta: 0.1,
    max_first_pass_drop: 0.1,
    max_cost_inversion_ratio: 1.05,
    cooldown_hours: 24,
  },
};

describe("SmartRoutingSettingsSection", () => {
  it("renders default disabled state and saves updated rollout", async () => {
    mocks.fetchSmartRoutingConfig.mockResolvedValue(DEFAULT_CONFIG);
    mocks.fetchProfilesList.mockResolvedValue({
      profiles: [
        { profile_id: "prof-fast", name: "Fast Profile" },
        { profile_id: "prof-deep", name: "Deep Profile" },
      ],
    });
    mocks.listRoutingCircuits.mockResolvedValue({ circuits: [], total: 0 });
    mocks.updateSmartRoutingConfig.mockResolvedValue({
      ...DEFAULT_CONFIG,
      enabled: true,
      rollout_percent: 25,
      fast_profile_id: "prof-fast",
    });

    const el = await mount();
    const checkbox = el.querySelector<HTMLInputElement>('[data-testid="smart-routing-enabled"]');
    const saveBtn = el.querySelector<HTMLButtonElement>('[data-testid="smart-routing-save"]');
    expect(checkbox).toBeTruthy();
    expect(checkbox?.checked).toBe(false);

    await act(async () => {
      checkbox?.click();
    });
    await act(async () => {
      saveBtn?.click();
    });

    expect(mocks.updateSmartRoutingConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        enabled: true,
      }),
    );
  });

  it("renders active circuit breakers and triggers 5% half_open probe", async () => {
    const activeCircuit = {
      break_id: "rcb_001122334455",
      project_id: "proj-1",
      use_id: "worker",
      state: "open" as const,
      from_profile_id: "prof-fast",
      fallback_profile_id: "prof-deep",
      trigger_reason: "cost_inversion",
      window_days: 14,
      sample_size: 24,
      routed_retry_rate: 0.25,
      baseline_retry_rate: 0.1,
      routed_mean_cost_usd: 1.2,
      baseline_mean_cost_usd: 1.0,
      sample_task_ids: ["task-1", "task-2"],
      eval_lead_status: "pending",
      opened_at: "2026-12-27T00:00:00Z",
      cooldown_until: "2026-12-28T00:00:00Z",
      cooldown_elapsed: false,
      reset_at: null,
      reset_by: null,
      reset_reason: "",
      updated_at: "2026-12-27T00:00:00Z",
    };

    mocks.fetchSmartRoutingConfig.mockResolvedValue({ ...DEFAULT_CONFIG, enabled: true, rollout_percent: 25 });
    mocks.fetchProfilesList.mockResolvedValue({ profiles: [] });
    mocks.listRoutingCircuits.mockResolvedValue({ circuits: [activeCircuit], total: 1 });
    mocks.resetRoutingCircuit.mockResolvedValue({
      circuit: { ...activeCircuit, state: "half_open" },
    });

    const el = await mount();
    expect(el.querySelector('[data-testid="smart-routing-circuits"]')).toBeTruthy();

    const halfOpenBtn = el.querySelector<HTMLButtonElement>('[data-testid="circuit-half-open-rcb_001122334455"]');
    expect(halfOpenBtn).toBeTruthy();
    await act(async () => {
      halfOpenBtn?.click();
    });

    expect(mocks.resetRoutingCircuit).toHaveBeenCalledWith(
      "rcb_001122334455",
      "half_open",
      "operator_half_open_probe",
    );
  });
});
