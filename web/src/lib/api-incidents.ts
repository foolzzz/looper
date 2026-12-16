import { callV1, V1Error } from "@/lib/v1";

export type IncidentSeverity = "info" | "warn" | "error" | "critical";
export type IncidentState = "open" | "acknowledged" | "resolved";
export type IncidentStateFilter = IncidentState | "active";

export interface SystemIncident {
  incident_id: string;
  dedup_key: string;
  source: string;
  component: string;
  severity: IncidentSeverity;
  state: IncidentState;
  summary: string;
  detail_json: string;
  remediation: string;
  occurrences: number;
  first_seen_at: string;
  last_seen_at: string;
  acknowledged_at: string | null;
  acknowledged_by: string | null;
  resolved_at: string | null;
  resolution_note: string | null;
}

export interface IncidentSummary {
  open: number;
  acknowledged: number;
  resolved: number;
  active: number;
  latest_active: SystemIncident | null;
}

export interface ListIncidentsRequest {
  state?: IncidentStateFilter;
  component?: string;
  limit?: number;
}

export interface ListIncidentsResult {
  incidents: SystemIncident[];
  summary: IncidentSummary;
}

export const INCIDENTS_CHANGED_EVENT = "looper:incidents-changed";

export function notifyIncidentsChanged(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(INCIDENTS_CHANGED_EVENT));
  }
}

async function request<T>(action: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const result = await callV1<T>(`/api/v1/incidents/${action}`, body, { signal });
  if (result && typeof result === "object" && "status" in result) {
    throw new V1Error(202, "unavailable", "操作需要确认，请刷新后重试。");
  }
  return result as T;
}

export async function listIncidents(
  body: ListIncidentsRequest = {},
  signal?: AbortSignal,
): Promise<ListIncidentsResult> {
  const payload: Record<string, unknown> = {};
  if (body.state) payload.state = body.state;
  if (body.component?.trim()) payload.component = body.component.trim();
  if (typeof body.limit === "number") payload.limit = body.limit;
  return request<ListIncidentsResult>("list", payload, signal);
}

export async function fetchIncidentSummary(signal?: AbortSignal): Promise<IncidentSummary> {
  return request<IncidentSummary>("summary", {}, signal);
}

export async function acknowledgeIncident(
  incidentId: string,
  actor?: string,
): Promise<SystemIncident> {
  const payload: Record<string, unknown> = { incident_id: incidentId };
  if (actor?.trim()) payload.actor = actor.trim();
  const res = await request<{ incident: SystemIncident }>("acknowledge", payload);
  notifyIncidentsChanged();
  return res.incident;
}

export async function resolveIncident(
  incidentId: string,
  note?: string,
): Promise<SystemIncident> {
  const payload: Record<string, unknown> = { incident_id: incidentId };
  if (note !== undefined) payload.note = note;
  const res = await request<{ incident: SystemIncident }>("resolve", payload);
  notifyIncidentsChanged();
  return res.incident;
}
