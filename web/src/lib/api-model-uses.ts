import type { ProviderNotice, SettingWarning } from "@/lib/api";
import { callV1, V1Error } from "@/lib/v1";

export type ModelUseGroup =
  | "conversation"
  | "task_execution"
  | "message_processing"
  | "review_advice"
  | "memory";

export type ModelUseFollows = "manager" | "previous_session" | "seat" | "planner";

export type ModelUseGlobalLayer = "builtin" | "system" | "role";
export type ModelUseLayer =
  | ModelUseGlobalLayer
  | "project"
  | "role_project"
  | "planner_task"
  | "planner_step"
  | "task";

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

export interface ModelUseFallbackStep {
  profile_id: string;
  name: string;
  runtime: string;
  provider_id: string;
  provider: string;
}

/** The profiles a launch of this use falls back to, in order. code marks a step that changes the runtime or the provider. */
export interface ModelUseFallback {
  chain: ModelUseFallbackStep[];
  cross_runtime: boolean;
  code: "cross_runtime_fallback" | null;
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
  /** role: shared role layer. use: this row's own pin. follow: not editable here. */
  setting_scope?: "role" | "use" | "follow";
  /** Why this row cannot be edited, when setting_scope is follow. */
  edit_reason?: string | null;
  /** The pinned profile id when this row has its own setting. */
  override_profile_id?: string | null;
  side_effects: string[];
  no_default: boolean;
  profile: ModelUseProfile | null;
  layer: ModelUseLayer | null;
  problem: string | null;
  /** What to know about this use that does not stop it: a small `max_turns` that is also a request limit. */
  notes: string[];
  /** null for a use whose launch has no fallback. */
  fallback?: ModelUseFallback | null;
  compatible_profiles: ModelUseCompatibleProfile[];
  overrides: ModelUseOverrides;
  /** Factual notices about the effective profile, e.g. a task Manager runtime without a shell sandbox. */
  warnings?: SettingWarning[];
}

export interface ModelUsesListResult {
  uses: ModelUseItem[];
  /** Whether a fallback may start another runtime: allow (default) or refuse. */
  cross_runtime_fallback?: "allow" | "refuse";
  /** False for a non-operator caller: the list stays readable, but the dashboard locks every write control on load. */
  operator: boolean;
}

/** The answer of model_uses.set / model_uses.clear: the write outcome and the refreshed use row. */
export interface ModelUseWriteResult {
  use_id: string;
  status: "applied" | "needs_acknowledgement";
  affected_subscriptions: number;
  use: ModelUseItem;
  /** Processor saves only: subscriptions whose next run moves to another provider. */
  notices?: ProviderNotice[];
  notices_omitted?: number;
  warnings?: SettingWarning[];
}

/** Read-only list of every model use point, its effective Agent Profile, constraints and override counts. */
export async function fetchModelUses(signal?: AbortSignal): Promise<ModelUsesListResult> {
  const result = await callV1<ModelUsesListResult>("/api/v1/model_uses/list", {}, { signal });
  if (result && typeof result === "object" && "status" in result && result.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", "The server asked to confirm a read.");
  }
  return result as ModelUsesListResult;
}

async function writeModelUse<T>(path: string, body: Record<string, unknown>): Promise<T> {
  const result = await callV1<T>(path, body);
  if (result && typeof result === "object" && "status" in result && result.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", "The server asked to confirm a write.");
  }
  return result as T;
}

/** Choose a use's global Agent Profile. A needs_acknowledgement answer writes nothing until acknowledged. */
export function setModelUse(
  useId: string,
  profileId: string,
  acknowledge = false,
): Promise<ModelUseWriteResult> {
  return writeModelUse("/api/v1/model_uses/set", {
    use_id: useId,
    profile_id: profileId,
    ...(acknowledge ? { acknowledge_invalidation: true } : {}),
  });
}

/** Remove a use's role-layer choice so it inherits again, with the same acknowledgement rule as set. */
export function clearModelUse(useId: string, acknowledge = false): Promise<ModelUseWriteResult> {
  return writeModelUse("/api/v1/model_uses/clear", {
    use_id: useId,
    ...(acknowledge ? { acknowledge_invalidation: true } : {}),
  });
}
