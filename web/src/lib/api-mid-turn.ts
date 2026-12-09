import { callV1, V1Error } from "@/lib/v1";

export type MidTurnMode = "off" | "on_demand" | "all";

export interface MidTurnSettings {
  enabled: boolean;
  on_demand: boolean;
}

/** Match the server's mode table (`looper/agents/mid_turn_input.py::mode`). */
export function midTurnMode(settings: MidTurnSettings): MidTurnMode {
  if (settings.enabled) return "all";
  return settings.on_demand ? "on_demand" : "off";
}

export async function fetchMidTurnSettings(signal?: AbortSignal): Promise<MidTurnSettings> {
  const [input, steer] = await Promise.all([
    callV1<{ enabled: boolean }>("/api/v1/mid_turn_input/get", {}, { signal }),
    callV1<{ on_demand: boolean }>("/api/v1/mid_turn_steer/get", {}, { signal }),
  ]);
  if ("status" in input) throw new V1Error(202, "unavailable", input.impact);
  if ("status" in steer) throw new V1Error(202, "unavailable", steer.impact);
  return { enabled: input.enabled, on_demand: steer.on_demand };
}

export async function updateMidTurnInput(enabled: boolean | null): Promise<{ enabled: boolean }> {
  const result = await callV1<{ enabled: boolean }>("/api/v1/mid_turn_input/update", { enabled });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

export async function updateMidTurnSteer(on_demand: boolean | null): Promise<{ on_demand: boolean }> {
  const result = await callV1<{ on_demand: boolean }>("/api/v1/mid_turn_steer/update", { on_demand });
  if ("status" in result) throw new V1Error(202, "unavailable", result.impact);
  return result;
}

/**
 * Transition `(enabled, on_demand)` to the canonical pair for `target`:
 * - `off`:       `{ enabled: false, on_demand: false }`
 * - `on_demand`: `{ enabled: false, on_demand: true }`
 * - `all`:       `{ enabled: true,  on_demand: false }`
 *
 * Updates only the keys that differ and reports intermediate state through `onProgress`
 * so a partial failure leaves the UI reflecting the persisted server state.
 */
export async function updateMidTurnMode(
  current: MidTurnSettings,
  target: MidTurnMode,
  onProgress?: (next: MidTurnSettings) => void,
): Promise<MidTurnSettings> {
  let state: MidTurnSettings = { ...current };
  if (target === "off") {
    if (state.enabled) {
      const next = await updateMidTurnInput(false);
      state = { ...state, enabled: next.enabled };
      onProgress?.(state);
    }
    if (state.on_demand) {
      const next = await updateMidTurnSteer(false);
      state = { ...state, on_demand: next.on_demand };
      onProgress?.(state);
    }
    return state;
  }
  if (target === "on_demand") {
    if (!state.on_demand) {
      const next = await updateMidTurnSteer(true);
      state = { ...state, on_demand: next.on_demand };
      onProgress?.(state);
    }
    if (state.enabled) {
      const next = await updateMidTurnInput(false);
      state = { ...state, enabled: next.enabled };
      onProgress?.(state);
    }
    return state;
  }
  if (!state.enabled) {
    const next = await updateMidTurnInput(true);
    state = { ...state, enabled: next.enabled };
    onProgress?.(state);
  }
  if (state.on_demand) {
    const next = await updateMidTurnSteer(false);
    state = { ...state, on_demand: next.on_demand };
    onProgress?.(state);
  }
  return state;
}
