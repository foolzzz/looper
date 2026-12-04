import type { SettingWarning } from "@/lib/api";
import { callV1, V1Error } from "@/lib/v1";

export type ModelUseGroup =
  | "conversation"
  | "task_execution"
  | "message_processing"
  | "review_advice"
  | "memory";

export type ModelUseFollows = "manager" | "previous_session" | "seat" | "planner";

export type ModelUseGlobalLayer = "builtin" | "system" | "role";

export interface DshPluginView {
  id: string;
  name: string;
  version: string;
  fingerprint: string;
  config_sha256: string;
}

export interface EngineOptionsView {
  dsh_plugins: DshPluginView[];
  unreadable?: string;
}

export interface ModelUseProfile {
  profile_id: string;
  name: string;
  runtime: string;
  model: string;
  effort: string | null;
  engine_options?: EngineOptionsView;
}

export interface ModelUseCompatibleProfile {
  profile_id: string;
  name: string;
  compatible: boolean;
  reasons: string[];
}

export interface ModelUseOverrides {
  project: number;
  task: number;
  schedule: number;
  manager: number;
  conversation: number;
}

export interface ModelUseItem {
  id: string;
  role: string;
  group: string;
  purpose: string;
  layers: string[];
  requires: string[];
  follows: ModelUseFollows | null;
  side_effects: string[];
  no_default: boolean;
  profile: ModelUseProfile | null;
  layer: ModelUseGlobalLayer | null;
  problem: string | null;
  /** What to know about this use that does not stop it: a small `max_turns` that is also a request limit. */
  notes: string[];
  compatible_profiles: ModelUseCompatibleProfile[];
  overrides: ModelUseOverrides;
  /** Factual notices about the effective profile, e.g. a task Manager runtime without a shell sandbox. */
  warnings?: SettingWarning[];
}

export interface ModelUsesListResult {
  uses: ModelUseItem[];
}

/** Read-only list of every model use point, its effective Agent Profile, constraints and override counts. */
export async function fetchModelUses(signal?: AbortSignal): Promise<ModelUsesListResult> {
  const result = await callV1<ModelUsesListResult>("/api/v1/model_uses/list", {}, { signal });
  if (result && typeof result === "object" && "status" in result && result.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", "The server asked to confirm a read.");
  }
  return result as ModelUsesListResult;
}
