import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export type SmartRoutingTier = "fast" | "standard" | "deep";
export type CircuitState = "open" | "half_open" | "closed";
export type ResetTargetState = "closed" | "half_open";

export type ProjectRoutingOptIn = {
  enabled: boolean;
  rollout_percent: number;
  fast_profile_id: string | null;
  deep_profile_id: string | null;
};

export type PhasePolicy = {
  allow_fast_phases: string[];
  lock_deep_phases: string[];
};

export type CircuitBreakerConfig = {
  enabled: boolean;
  window_days: number;
  min_samples: number;
  max_retry_rate_delta: number;
  max_first_pass_drop: number;
  max_cost_inversion_ratio: number;
  cooldown_hours: number;
};

export type SmartRoutingConfig = {
  enabled: boolean;
  rollout_percent: number;
  fast_profile_id: string | null;
  standard_profile_id: string | null;
  deep_profile_id: string | null;
  project_opt_in: Record<string, ProjectRoutingOptIn>;
  phase_policy: PhasePolicy;
  circuit_breaker: CircuitBreakerConfig;
};

export type SmartRoutingConfigPatch = Partial<SmartRoutingConfig>;

export type RoutingCircuitRecord = {
  break_id: string;
  project_id: string;
  use_id: string;
  state: CircuitState;
  from_profile_id: string;
  fallback_profile_id: string;
  trigger_reason: string;
  window_days: number;
  sample_size: number;
  routed_retry_rate: number | null;
  baseline_retry_rate: number | null;
  routed_mean_cost_usd: number | null;
  baseline_mean_cost_usd: number | null;
  sample_task_ids: string[];
  eval_lead_status: string;
  opened_at: string | null;
  cooldown_until: string | null;
  cooldown_elapsed: boolean;
  reset_at: string | null;
  reset_by: string | null;
  reset_reason: string;
  updated_at: string | null;
};

function unwrap<T>(answer: T | V1PendingConfirmation, fallback: string): T {
  if (answer && typeof answer === "object" && "status" in answer) {
    throw new V1Error(202, "unavailable", fallback);
  }
  return answer;
}

export async function fetchSmartRoutingConfig(signal?: AbortSignal): Promise<SmartRoutingConfig> {
  return unwrap(
    await callV1<SmartRoutingConfig>("/api/v1/smart_routing/get", {}, { signal }),
    "Failed to load smart routing configuration.",
  );
}

export async function updateSmartRoutingConfig(
  patch: SmartRoutingConfigPatch,
): Promise<SmartRoutingConfig> {
  return unwrap(
    await callV1<SmartRoutingConfig>("/api/v1/smart_routing/update", patch),
    "Failed to save smart routing configuration.",
  );
}

export async function listRoutingCircuits(
  filters: { project_id?: string | null; use_id?: string | null; state?: CircuitState; limit?: number } = {},
  signal?: AbortSignal,
): Promise<{ circuits: RoutingCircuitRecord[]; total: number }> {
  return unwrap(
    await callV1<{ circuits: RoutingCircuitRecord[]; total: number }>(
      "/api/v1/smart_routing/circuits_list",
      filters,
      { signal },
    ),
    "Failed to load routing circuit breakers.",
  );
}

export async function resetRoutingCircuit(
  break_id: string,
  target_state: ResetTargetState,
  reason = "",
): Promise<{ circuit: RoutingCircuitRecord }> {
  return unwrap(
    await callV1<{ circuit: RoutingCircuitRecord }>("/api/v1/smart_routing/circuit_reset", {
      break_id,
      target_state,
      reason,
    }),
    "Failed to reset routing circuit breaker.",
  );
}
