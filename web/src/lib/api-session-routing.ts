import { botSessionHref, type BotSessionItem } from "@/lib/api-sessions";
import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation, workManagerSub } from "@/lib/work";

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return (
    typeof value === "object"
    && value !== null
    && (value as { status?: unknown }).status === "needs_confirmation"
  );
}

export type SessionRouteTargetMode = "existing_session" | "new_session";
export type SessionRouteKind =
  | "auto_route"
  | "transfer"
  | "consult"
  | "manual_reroute"
  | "reassigned"
  | "recalled";
export type SessionRouteState = "proposed" | "routed" | "rerouted" | "recalled" | "needs_you";

export interface RouteCandidate {
  to_bot_id: string;
  to_bot_name?: string;
  target_session_key?: string;
  label?: string;
  reason?: string;
  confidence?: number;
}

export interface SessionRouteEvent {
  id: string;
  source_bot_id: string;
  source_session_key: string;
  source_message_id: string | null;
  from_bot_id: string;
  to_bot_id: string;
  target_session_key: string;
  target_mode: SessionRouteTargetMode;
  route_kind: SessionRouteKind;
  confidence: number | null;
  hop_depth: number;
  visited_sessions: string[];
  project_id: string | null;
  subject: string;
  brief: string;
  handoff_summary: string | null;
  candidates: RouteCandidate[];
  state: SessionRouteState;
  rerouted_to_event_id: string | null;
  correlation_id: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface ParsedRouteCapsuleBlock {
  kind: "capsule";
  event_id: string;
  state: SessionRouteState;
  route_kind: SessionRouteKind;
  from_bot_id: string;
  from_bot_name: string;
  to_bot_id: string;
  to_bot_name: string;
  target_session_key: string;
  chat_session_id: string | null;
  legacy_task_id: string | null;
  target_mode: SessionRouteTargetMode;
  subject: string;
  project_id: string | null;
  confidence: number | null;
  hop_depth: number;
  collab_id?: string | null;
  raw: string;
}

export interface ParsedRouteProposalBlock {
  kind: "proposal";
  event_id: string;
  state: SessionRouteState;
  needs_you: boolean;
  reason: string;
  from_bot_id: string;
  from_bot_name: string;
  to_bot_id?: string;
  to_bot_name?: string;
  subject: string;
  confidence: number | null;
  hop_depth: number;
  max_hops?: number;
  candidates: RouteCandidate[];
  raw: string;
}

export type ParsedRouteBlock = ParsedRouteCapsuleBlock | ParsedRouteProposalBlock;

export interface ParsedRouteMessage {
  prose: string;
  blocks: ParsedRouteBlock[];
}

export interface RerouteSessionResult {
  original_event: SessionRouteEvent;
  new_event: SessionRouteEvent;
  target_session: BotSessionItem;
  stopped_previous: boolean;
  learning_tag: string;
}

export interface RecallSessionResult {
  event: SessionRouteEvent;
  stopped_target: boolean;
}

export interface ReassignBotResult {
  session: BotSessionItem;
  route_event: SessionRouteEvent;
  chat_session_id: string;
  handoff_brief: string;
  learning_tag: string;
}

export interface ConfirmProposalResult {
  event: SessionRouteEvent;
  target_session: BotSessionItem;
  correlation_id: string | null;
}

export function isUnsupportedRoutingError(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (err instanceof V1Error && err.status === 404) return true;
  return false;
}

export async function listSessionRouteEvents(
  params: {
    bot_id?: string;
    session_key?: string;
    state?: SessionRouteState;
    limit?: number;
  } = {},
  signal?: AbortSignal,
): Promise<{ events: SessionRouteEvent[]; unsupported?: boolean }> {
  try {
    const res = await callV1<{ events?: SessionRouteEvent[] }>(
      "/api/v1/session_routing/events_list",
      params,
      { signal },
    );
    if (res && typeof res === "object" && !isPendingConfirmation(res) && Array.isArray(res.events)) {
      return { events: res.events };
    }
    return { events: [], unsupported: true };
  } catch (err) {
    if (isUnsupportedRoutingError(err)) {
      return { events: [], unsupported: true };
    }
    throw err;
  }
}

export async function rerouteSessionEvent(params: {
  event_id: string;
  to_bot_id: string;
  target_session_key?: string;
  project_id?: string | null;
  handoff_summary?: string;
}): Promise<RerouteSessionResult> {
  const res = await callV1<RerouteSessionResult>("/api/v1/session_routing/reroute", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("new_event" in res)) {
    throw new Error("session_routing.reroute returned an unexpected response");
  }
  return res;
}

export async function recallSessionEvent(params: {
  event_id: string;
  reason?: string;
}): Promise<RecallSessionResult> {
  const res = await callV1<RecallSessionResult>("/api/v1/session_routing/recall", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("event" in res)) {
    throw new Error("session_routing.recall returned an unexpected response");
  }
  return res;
}

export async function reassignSessionBot(params: {
  from_bot_id: string;
  session_key: string;
  to_bot_id: string;
  handoff_summary?: string;
}): Promise<ReassignBotResult> {
  const res = await callV1<ReassignBotResult>("/api/v1/session_routing/reassign_bot", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("session" in res)) {
    throw new Error("session_routing.reassign_bot returned an unexpected response");
  }
  return res;
}

export async function confirmRouteProposal(params: {
  event_id: string;
  to_bot_id?: string;
  target_session_key?: string;
  candidate_index?: number;
  idempotency_key?: string;
  project_id?: string | null;
}): Promise<ConfirmProposalResult> {
  const res = await callV1<ConfirmProposalResult>("/api/v1/session_routing/confirm_proposal", params);
  if (!res || typeof res !== "object" || isPendingConfirmation(res) || !("event" in res)) {
    throw new Error("session_routing.confirm_proposal returned an unexpected response");
  }
  return res;
}

/** Look up a single routing event by id (used to reconcile settled state after lost responses or conflicts). */
export async function findSessionRouteEventById(
  eventId: string,
  options: { bot_id?: string; session_key?: string; limit?: number } = {},
  signal?: AbortSignal,
): Promise<SessionRouteEvent | null> {
  const res = await listSessionRouteEvents(
    {
      ...(options.bot_id ? { bot_id: options.bot_id } : {}),
      ...(options.session_key ? { session_key: options.session_key } : {}),
      limit: options.limit ?? 50,
    },
    signal,
  );
  if (res.unsupported) return null;
  return res.events.find((ev) => ev.id === eventId) ?? null;
}

/** Build a canonical Work hash URL for a routed Bot Session using `botSessionHref` / `workManagerSub`. */
export function routeTargetHref(
  botId: string,
  sessionKey: string,
  chatSessionId?: string | null,
  legacyTaskId?: string | null,
): string {
  const resolvedTaskId =
    legacyTaskId
    || (sessionKey.startsWith("task:web:") ? sessionKey.slice("task:web:".length) : null);
  const resolvedChatId =
    chatSessionId
    || (sessionKey.startsWith("workspace:web:")
      ? sessionKey.slice("workspace:web:".length)
      : sessionKey.startsWith("operator:web:")
        ? sessionKey.slice("operator:web:".length)
        : "");
  if (resolvedTaskId || resolvedChatId) {
    return botSessionHref({
      bot_id: botId || "manager",
      chat_session_id: resolvedChatId || (resolvedTaskId ? `task-chat:${resolvedTaskId}` : ""),
      legacy_task_id: resolvedTaskId,
    });
  }
  return `#work/${workManagerSub(botId || "manager")}`;
}

const ROUTE_LINE_RE = /^\[(ROUTE_CAPSULE|ROUTE_PROPOSAL)\s+#([A-Za-z0-9_-]+)\](\{.*\})\s*$/;

/** Extract structured `[ROUTE_CAPSULE #<id>]{json}` and `[ROUTE_PROPOSAL #<id>]{json}` blocks from assistant prose. */
export function parseRouteCapsuleBlocks(content: string): ParsedRouteMessage {
  if (!content.includes("[ROUTE_CAPSULE") && !content.includes("[ROUTE_PROPOSAL")) {
    return { prose: content, blocks: [] };
  }
  const normalized = content.replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  const keptLines: string[] = [];
  const blocks: ParsedRouteBlock[] = [];

  for (const line of lines) {
    const trimmed = line.trim();
    const match = trimmed.match(ROUTE_LINE_RE);
    if (!match) {
      keptLines.push(line);
      continue;
    }
    const [, tag, eventId, rawJson] = match;
    try {
      const parsed = JSON.parse(rawJson) as Record<string, unknown>;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        keptLines.push(line);
        continue;
      }
      if (tag === "ROUTE_CAPSULE") {
        blocks.push({
          kind: "capsule",
          event_id: String(parsed.event_id ?? eventId),
          state: (parsed.state as SessionRouteState) || "routed",
          route_kind: (parsed.route_kind as SessionRouteKind) || "auto_route",
          from_bot_id: String(parsed.from_bot_id ?? "manager"),
          from_bot_name:
            typeof parsed.from_bot_name === "string" && parsed.from_bot_name.trim()
              ? parsed.from_bot_name.trim()
              : typeof parsed.from_bot_id === "string" && parsed.from_bot_id !== "manager"
                ? parsed.from_bot_id
                : "",
          to_bot_id: String(parsed.to_bot_id ?? ""),
          to_bot_name: String(parsed.to_bot_name ?? parsed.to_bot_id ?? ""),
          target_session_key: String(parsed.target_session_key ?? "main"),
          chat_session_id: typeof parsed.chat_session_id === "string" ? parsed.chat_session_id : null,
          legacy_task_id: typeof parsed.legacy_task_id === "string" ? parsed.legacy_task_id : null,
          target_mode: parsed.target_mode === "existing_session" ? "existing_session" : "new_session",
          subject: String(parsed.subject ?? ""),
          project_id: typeof parsed.project_id === "string" ? parsed.project_id : null,
          confidence: typeof parsed.confidence === "number" ? parsed.confidence : null,
          hop_depth: typeof parsed.hop_depth === "number" ? parsed.hop_depth : 1,
          collab_id: typeof parsed.collab_id === "string" ? parsed.collab_id : null,
          raw: trimmed,
        });
      } else {
        const rawCands = Array.isArray(parsed.candidates) ? parsed.candidates : [];
        const candidates: RouteCandidate[] = rawCands
          .filter((c): c is Record<string, unknown> => Boolean(c && typeof c === "object" && "to_bot_id" in c))
          .map((c) => ({
            to_bot_id: String(c.to_bot_id ?? ""),
            to_bot_name: typeof c.to_bot_name === "string" ? c.to_bot_name : undefined,
            target_session_key: typeof c.target_session_key === "string" ? c.target_session_key : "new",
            label: typeof c.label === "string" ? c.label : undefined,
            reason: typeof c.reason === "string" ? c.reason : undefined,
            confidence: typeof c.confidence === "number" ? c.confidence : undefined,
          }))
          .filter((c) => c.to_bot_id.length > 0);
        blocks.push({
          kind: "proposal",
          event_id: String(parsed.event_id ?? eventId),
          state: (parsed.state as SessionRouteState) || (parsed.needs_you ? "needs_you" : "proposed"),
          needs_you: Boolean(parsed.needs_you || parsed.state === "needs_you"),
          reason: String(parsed.reason ?? "low_confidence"),
          from_bot_id: String(parsed.from_bot_id ?? "manager"),
          from_bot_name:
            typeof parsed.from_bot_name === "string" && parsed.from_bot_name.trim()
              ? parsed.from_bot_name.trim()
              : typeof parsed.from_bot_id === "string" && parsed.from_bot_id !== "manager"
                ? parsed.from_bot_id
                : "",
          to_bot_id: typeof parsed.to_bot_id === "string" ? parsed.to_bot_id : undefined,
          to_bot_name: typeof parsed.to_bot_name === "string" ? parsed.to_bot_name : undefined,
          subject: String(parsed.subject ?? ""),
          confidence: typeof parsed.confidence === "number" ? parsed.confidence : null,
          hop_depth: typeof parsed.hop_depth === "number" ? parsed.hop_depth : 1,
          max_hops: typeof parsed.max_hops === "number" ? parsed.max_hops : undefined,
          candidates,
          raw: trimmed,
        });
      }
    } catch {
      keptLines.push(line);
    }
  }

  if (blocks.length === 0) {
    return { prose: content, blocks: [] };
  }

  const prose = keptLines
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  return { prose, blocks };
}
