import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export type WebhookWhereOp = "eq" | "neq" | "in" | "contains" | "prefix" | "exists";
export type WebhookTargetKind = "manager" | "task";
export type WebhookDeliveryStatus = "accepted" | "folded" | "filtered" | "duplicate" | "failed";

export interface WebhookWhereRule {
  path: string;
  op: WebhookWhereOp;
  value?: unknown;
}

export interface WebhookDefinition {
  webhook_id: string;
  name: string;
  enabled: boolean;
  secret_hint: string;
  signature_header: string;
  where_rules: WebhookWhereRule[];
  pick_paths: string[];
  subject_from: string[];
  target_kind: WebhookTargetKind;
  target_manager_id: string;
  target_project_id: string | null;
  prompt_template: string;
  endpoint_path: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface WebhookDelivery {
  delivery_id: string;
  webhook_id: string;
  external_event_id: string;
  subject_key: string;
  status: WebhookDeliveryStatus;
  target_ref: string;
  picked_payload: Record<string, unknown>;
  error: string;
  received_at: string | null;
}

export interface WebhookCreateInput {
  webhook_id?: string;
  name: string;
  enabled?: boolean;
  signature_header?: string;
  where_rules?: WebhookWhereRule[];
  pick_paths?: string[];
  subject_from?: string[];
  target_kind: WebhookTargetKind;
  target_manager_id?: string;
  target_project_id?: string | null;
  prompt_template?: string;
}

export interface WebhookUpdateInput {
  webhook_id: string;
  name?: string;
  enabled?: boolean;
  signature_header?: string;
  where_rules?: WebhookWhereRule[];
  pick_paths?: string[];
  subject_from?: string[];
  target_kind?: WebhookTargetKind;
  target_manager_id?: string;
  target_project_id?: string | null;
  prompt_template?: string;
}

export interface WebhookTestFireResult {
  http_status: number;
  status: WebhookDeliveryStatus;
  delivery_id: string;
  subject_key: string;
  target_ref: string;
  error?: string;
}

function isPending(result: unknown): result is V1PendingConfirmation {
  return (
    typeof result === "object"
    && result !== null
    && "status" in result
    && (result as { status?: unknown }).status === "needs_confirmation"
  );
}

function unwrap<T>(result: T | V1PendingConfirmation): T {
  if (isPending(result)) {
    throw new V1Error(202, "unavailable", result.impact || "需要确认");
  }
  return result;
}

export async function fetchWebhooks(signal?: AbortSignal): Promise<WebhookDefinition[]> {
  const result = unwrap(
    await callV1<{ webhooks: WebhookDefinition[] }>("/api/v1/webhooks/list", {}, { signal }),
  );
  return result.webhooks;
}

export async function createWebhook(
  input: WebhookCreateInput,
): Promise<{ webhook: WebhookDefinition; signing_secret: string }> {
  return unwrap(
    await callV1<{ webhook: WebhookDefinition; signing_secret: string }>("/api/v1/webhooks/create", { ...input }),
  );
}

export async function updateWebhook(input: WebhookUpdateInput): Promise<WebhookDefinition> {
  const result = unwrap(
    await callV1<{ webhook: WebhookDefinition }>("/api/v1/webhooks/update", { ...input }),
  );
  return result.webhook;
}

export async function deleteWebhook(webhookId: string): Promise<string> {
  const result = unwrap(
    await callV1<{ deleted: string }>("/api/v1/webhooks/delete", { webhook_id: webhookId }),
  );
  return result.deleted;
}

export async function rotateWebhookSecret(
  webhookId: string,
): Promise<{ webhook: WebhookDefinition; signing_secret: string }> {
  return unwrap(
    await callV1<{ webhook: WebhookDefinition; signing_secret: string }>("/api/v1/webhooks/rotate_secret", {
      webhook_id: webhookId,
    }),
  );
}

export async function fetchWebhookDeliveries(
  params?: { webhook_id?: string; limit?: number },
  signal?: AbortSignal,
): Promise<WebhookDelivery[]> {
  const body: Record<string, unknown> = {};
  if (params?.webhook_id) body.webhook_id = params.webhook_id;
  if (params?.limit !== undefined) body.limit = params.limit;
  const result = unwrap(
    await callV1<{ deliveries: WebhookDelivery[] }>("/api/v1/webhooks/deliveries_list", body, { signal }),
  );
  return result.deliveries;
}

export async function testFireWebhook(input: {
  webhook_id: string;
  payload?: Record<string, unknown>;
  external_event_id?: string;
}): Promise<WebhookTestFireResult> {
  return unwrap(await callV1<WebhookTestFireResult>("/api/v1/webhooks/test_fire", { ...input }));
}
