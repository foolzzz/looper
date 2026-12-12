import { callV1, V1Error } from "@/lib/v1";

export type RoutingRuleAction = "route_to" | "narrow_pool" | "ignore";
export type RuleChannelType = "lark" | "lark_bot" | "telegram";
export type RuleChatKind = "direct" | "group";
export type RuleTriggerKind = "mention" | "ambient" | "direct";
export type RuleSenderKind = "operator" | "person" | "bot";

export interface RoutingRule {
  id: string;
  name: string;
  enabled: boolean;
  priority: number;
  channel_id: string | null;
  channel_type: RuleChannelType | null;
  chat_id: string | null;
  chat_kind: RuleChatKind | null;
  trigger_kind: RuleTriggerKind | null;
  sender_kind: RuleSenderKind | null;
  text_regex: string | null;
  action: RoutingRuleAction;
  target_manager_id: string | null;
  pool_manager_ids: string[];
  created_at: string;
  updated_at: string;
}

export interface RoutingRuleCreateInput {
  name: string;
  action: RoutingRuleAction;
  enabled?: boolean;
  priority?: number;
  channel_id?: string | null;
  channel_type?: RuleChannelType | null;
  chat_id?: string | null;
  chat_kind?: RuleChatKind | null;
  trigger_kind?: RuleTriggerKind | null;
  sender_kind?: RuleSenderKind | null;
  text_regex?: string | null;
  target_manager_id?: string | null;
  pool_manager_ids?: string[];
}

export type RoutingRuleUpdateFields = Partial<RoutingRuleCreateInput>;

export interface RoutingSimulateInput {
  channel_id: string;
  chat_id: string;
  chat_kind: RuleChatKind;
  trigger_kind: RuleTriggerKind;
  sender_id?: string | null;
  is_operator?: boolean;
  person?: boolean;
  text: string;
  reply_refs?: string[];
  thread_id?: string | null;
  use_llm?: boolean;
}

export interface RoutingSimulateResult {
  action: "route" | "ignore";
  manager_id: string | null;
  route_layer: string;
  matched_rule_id: string | null;
  matched_rule_name: string | null;
  confidence: number | null;
  reason: string;
  r0_eligible_ids: string[];
  auto_pool_ids: string[];
  effective_scope_id: string | null;
  latency_ms: number;
}

export interface RoutingMetrics {
  total: number;
  routed: number;
  ignored: number;
  ignore_rate: number | null;
  fallback_rate: number | null;
  rate_limited_count: number;
  r0_pruned_total: number;
  by_layer: Record<string, number>;
  by_manager: Record<string, number>;
  r4_calls: number;
  r4_latency_p50_ms: number | null;
  r4_latency_p95_ms: number | null;
  r4_error_count: number;
  r4_error_rate: number | null;
  r4_alert: boolean;
}

export async function fetchRoutingRules(
  filters: { enabled_only?: boolean; channel_id?: string } = {},
  signal?: AbortSignal,
): Promise<RoutingRule[]> {
  const result = await callV1<{ rules: RoutingRule[] }>("/api/v1/routing_rules/list", filters, { signal });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result.rules;
}

export async function createRoutingRule(input: RoutingRuleCreateInput): Promise<RoutingRule> {
  const result = await callV1<{ rule: RoutingRule }>("/api/v1/routing_rules/create", input);
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result.rule;
}

export async function updateRoutingRule(ruleId: string, fields: RoutingRuleUpdateFields): Promise<RoutingRule> {
  const result = await callV1<{ rule: RoutingRule }>("/api/v1/routing_rules/update", {
    rule_id: ruleId,
    fields,
  });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result.rule;
}

export async function deleteRoutingRule(ruleId: string): Promise<{ rule_id: string; deleted: boolean }> {
  const result = await callV1<{ rule_id: string; deleted: boolean }>("/api/v1/routing_rules/delete", {
    rule_id: ruleId,
  });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

export async function simulateRouting(input: RoutingSimulateInput): Promise<RoutingSimulateResult> {
  const result = await callV1<RoutingSimulateResult>("/api/v1/routing/simulate", input);
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result;
}

export async function fetchRoutingMetrics(days = 7, signal?: AbortSignal): Promise<RoutingMetrics> {
  const result = await callV1<{ routing: RoutingMetrics }>("/api/v1/manager_metrics/get", { days }, { signal });
  if ("status" in result) throw new V1Error(202, "needs_confirmation", result.impact);
  return result.routing;
}
