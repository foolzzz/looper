import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";
import { isMissingOperation } from "@/lib/work";

export type LlmTraceCacheStatus = "hit" | "partial" | "miss" | "na";

export interface LlmTraceSearchRequest {
  query?: string;
  task_id?: string;
  agent_id?: string;
  model?: string;
  tool_name?: string;
  has_error?: boolean;
  cache_miss?: boolean;
  since?: string;
  until?: string;
  cursor_id?: string | number | null;
  limit?: number;
}

export interface LlmTraceSearchItem {
  id: string | number;
  task_id: string | null;
  agent_id: string | null;
  route_id: string | null;
  started_at: string;
  duration_ms: number;
  ttfb_ms: number | null;
  model: string;
  status: number | string | null;
  outcome: string;
  error: string | null;
  tool_names: string[];
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cache_hit_ratio: number | null;
  cache_miss: boolean;
  context_window_ratio: number | null;
  snippet: string;
}

export interface LlmTraceSearchResponse {
  items: LlmTraceSearchItem[];
  next_cursor_id: string | number | null;
  total_matched_estimate: number;
}

export interface LlmTraceWaterfallRequest {
  task_id: string;
  include_subworkers?: boolean;
  limit?: number;
}

export interface LlmTraceWaterfallSpan {
  request_id: string | number;
  turn_index: number;
  started_at: string;
  offset_ms: number;
  duration_ms: number;
  ttfb_ms: number | null;
  model: string;
  outcome: string;
  has_error: boolean;
  tool_names: string[];
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cache_miss: boolean;
}

export interface LlmTraceWaterfallLane {
  agent_id: string;
  role: string;
  label: string;
  parent_agent_id: string | null;
  spans: LlmTraceWaterfallSpan[];
}

export interface LlmTraceDedupStats {
  logical_bytes: number;
  compressed_bytes: number;
  saving_ratio: number;
}

export interface LlmTraceWaterfallResponse {
  task_id: string;
  axis_start_at: string | null;
  axis_end_at: string | null;
  total_duration_ms: number;
  lanes: LlmTraceWaterfallLane[];
  dedup_stats: LlmTraceDedupStats | null;
}

export interface LlmTraceRequestDetailRequest {
  request_id: string | number;
  include_raw_json?: boolean;
}

export interface LlmTraceBlock {
  type?: string;
  text?: string;
  name?: string;
  input?: unknown;
  content?: unknown;
  [key: string]: unknown;
}

export interface LlmTraceMessage {
  role: string;
  content: string | LlmTraceBlock[] | unknown;
  name?: string;
  tool_call_id?: string;
  [key: string]: unknown;
}

export interface LlmTraceToolSchema {
  name: string;
  description?: string;
  input_schema?: unknown;
  parameters?: unknown;
  [key: string]: unknown;
}

export interface LlmTraceRequestDetail {
  metadata: {
    id: string | number;
    task_id: string | null;
    agent_id: string | null;
    route_id: string | null;
    started_at: string;
    duration_ms: number;
    ttfb_ms: number | null;
    model: string;
    status: number | string | null;
    outcome: string;
    error: string | null;
    turn_index?: number | null;
  };
  system_blocks: Array<string | LlmTraceBlock>;
  tools_schema: LlmTraceToolSchema[];
  messages: LlmTraceMessage[];
  thinking_blocks: Array<string | LlmTraceBlock>;
  response_blocks: Array<string | LlmTraceBlock>;
  usage: {
    input_tokens: number;
    output_tokens: number;
    cache_read_tokens: number;
    cache_write_tokens: number;
    total_tokens?: number;
  };
  context_window: {
    used_tokens: number;
    max_tokens: number;
    occupancy_ratio: number;
  } | null;
  cache: {
    read_tokens: number;
    write_tokens: number;
    hit_ratio: number | null;
    status: LlmTraceCacheStatus;
  };
  prev_request_id: string | number | null;
  next_request_id: string | number | null;
  raw_request_json?: unknown;
  raw_response_json?: unknown;
  body_sanitized: boolean;
}

export interface LlmTraceTurnDiffRequest {
  base_request_id: string | number;
  target_request_id: string | number;
}

export interface LlmTraceMutatedMessage {
  index: number;
  role: string;
  summary_diff: string;
}

export interface LlmTraceTurnDiffResponse {
  base_request_id: string | number;
  target_request_id: string | number;
  prefix_broken: boolean;
  first_diverged_section: "system" | "tools" | "messages" | null;
  first_diverged_index: number | null;
  token_delta: {
    input_delta: number;
    cache_read_delta: number;
    cache_write_delta: number;
    estimated_bloat_cause: string | null;
  };
  sections: {
    system_diff: string;
    tools_added: string[];
    tools_removed: string[];
    tools_modified: string[];
    messages_added_count: number;
    messages_mutated: LlmTraceMutatedMessage[];
  };
}

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value
      && typeof value === "object"
      && (value as { status?: unknown }).status === "needs_confirmation",
  );
}

/**
 * Strictly parse a positive safe integer LLM trace request ID.
 */
export function parseTraceRequestId(raw: string | number | null | undefined): number | null {
  if (typeof raw === "number") {
    return Number.isSafeInteger(raw) && raw > 0 ? raw : null;
  }
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^[1-9]\d*$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

/**
 * True when `/api/v1/llm_traces/*` is disabled (`workbench.trace_inspector.enabled = false`,
 * 403 FORBIDDEN / feature_disabled) or the endpoint itself is not exposed on this server.
 * A plain 404/NOT_FOUND for an individual expired request record is NOT treated as feature-disabled.
 */
export function isLlmTracesUnavailableError(err: unknown): boolean {
  if (isMissingOperation(err)) return true;
  if (err instanceof V1Error) {
    if (err.status === 403) return true;
    const msg = (err.message || "").toLowerCase();
    if (msg.includes("feature_disabled") || msg.includes("trace_inspector") || msg.includes("unknown operation")) {
      return err.status >= 400 && err.status < 500;
    }
  }
  return false;
}

export function isLlmTraceRecordMissingError(err: unknown): boolean {
  if (isMissingOperation(err)) return false;
  if (err instanceof V1Error) {
    return err.status === 404 || err.code === "not_found";
  }
  return false;
}

export function isLlmTraceMissingPartError(err: unknown): boolean {
  if (!(err instanceof V1Error)) return false;
  const msg = (err.message || "").toLowerCase();
  return (
    msg.includes("missing_part")
    || msg.includes("missing part")
    || msg.includes("missing_request_part")
    || msg.includes("missing request part")
    || msg.includes("incomplete")
    || msg.includes("evicted")
    || (err.code === "unavailable" && (msg.includes("part") || msg.includes("body") || msg.includes("blob")))
  );
}

export async function searchLlmTraces(
  req: LlmTraceSearchRequest,
  signal?: AbortSignal,
): Promise<LlmTraceSearchResponse> {
  const res = await callV1<LlmTraceSearchResponse>(
    "/api/v1/llm_traces/search",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    items: Array.isArray(res.items) ? res.items : [],
    next_cursor_id: res.next_cursor_id ?? null,
    total_matched_estimate: Number(res.total_matched_estimate) || 0,
  };
}

export async function fetchLlmTraceWaterfall(
  req: LlmTraceWaterfallRequest,
  signal?: AbortSignal,
): Promise<LlmTraceWaterfallResponse> {
  const res = await callV1<LlmTraceWaterfallResponse>(
    "/api/v1/llm_traces/waterfall",
    req as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    task_id: res.task_id ?? req.task_id,
    axis_start_at: typeof res.axis_start_at === "string" ? res.axis_start_at : null,
    axis_end_at: typeof res.axis_end_at === "string" ? res.axis_end_at : null,
    total_duration_ms: Number(res.total_duration_ms) || 0,
    lanes: Array.isArray(res.lanes) ? res.lanes : [],
    dedup_stats: res.dedup_stats ?? null,
  };
}

export async function fetchLlmTraceRequestDetail(
  req: LlmTraceRequestDetailRequest,
  signal?: AbortSignal,
): Promise<LlmTraceRequestDetail> {
  const numericId = parseTraceRequestId(req.request_id);
  if (numericId === null) {
    throw new V1Error(400, "invalid", `Invalid trace request_id: ${String(req.request_id)}`);
  }
  const res = await callV1<{ request?: LlmTraceRequestDetail } & Partial<LlmTraceRequestDetail>>(
    "/api/v1/llm_traces/request_detail",
    { ...req, request_id: numericId } as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  const detail = (res.request ?? res) as LlmTraceRequestDetail;
  return {
    metadata: detail.metadata ?? {
      id: req.request_id,
      task_id: null,
      agent_id: null,
      route_id: null,
      started_at: "",
      duration_ms: 0,
      ttfb_ms: null,
      model: "",
      status: null,
      outcome: "ok",
      error: null,
    },
    system_blocks: Array.isArray(detail.system_blocks) ? detail.system_blocks : [],
    tools_schema: Array.isArray(detail.tools_schema) ? detail.tools_schema : [],
    messages: Array.isArray(detail.messages) ? detail.messages : [],
    thinking_blocks: Array.isArray(detail.thinking_blocks) ? detail.thinking_blocks : [],
    response_blocks: Array.isArray(detail.response_blocks) ? detail.response_blocks : [],
    usage: detail.usage ?? {
      input_tokens: 0,
      output_tokens: 0,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
    },
    context_window: detail.context_window ?? null,
    cache: detail.cache ?? {
      read_tokens: 0,
      write_tokens: 0,
      hit_ratio: null,
      status: "na",
    },
    prev_request_id: detail.prev_request_id ?? null,
    next_request_id: detail.next_request_id ?? null,
    raw_request_json: detail.raw_request_json,
    raw_response_json: detail.raw_response_json,
    body_sanitized: detail.body_sanitized !== false,
  };
}

export async function diffLlmTraceTurns(
  req: LlmTraceTurnDiffRequest,
  signal?: AbortSignal,
): Promise<LlmTraceTurnDiffResponse> {
  const baseId = parseTraceRequestId(req.base_request_id);
  const targetId = parseTraceRequestId(req.target_request_id);
  if (baseId === null || targetId === null) {
    throw new V1Error(
      400,
      "invalid",
      `Invalid trace diff request IDs: ${String(req.base_request_id)}, ${String(req.target_request_id)}`,
    );
  }
  const res = await callV1<LlmTraceTurnDiffResponse>(
    "/api/v1/llm_traces/diff_turns",
    { ...req, base_request_id: baseId, target_request_id: targetId } as unknown as Record<string, unknown>,
    { signal },
  );
  if (isPendingConfirmation(res)) {
    throw new V1Error(202, "unavailable", res.impact || "Confirmation required");
  }
  return {
    base_request_id: res.base_request_id ?? req.base_request_id,
    target_request_id: res.target_request_id ?? req.target_request_id,
    prefix_broken: Boolean(res.prefix_broken),
    first_diverged_section: res.first_diverged_section ?? null,
    first_diverged_index: typeof res.first_diverged_index === "number" ? res.first_diverged_index : null,
    token_delta: res.token_delta ?? {
      input_delta: 0,
      cache_read_delta: 0,
      cache_write_delta: 0,
      estimated_bloat_cause: null,
    },
    sections: {
      system_diff: res.sections?.system_diff ?? "",
      tools_added: Array.isArray(res.sections?.tools_added) ? res.sections.tools_added : [],
      tools_removed: Array.isArray(res.sections?.tools_removed) ? res.sections.tools_removed : [],
      tools_modified: Array.isArray(res.sections?.tools_modified) ? res.sections.tools_modified : [],
      messages_added_count: Number(res.sections?.messages_added_count) || 0,
      messages_mutated: Array.isArray(res.sections?.messages_mutated) ? res.sections.messages_mutated : [],
    },
  };
}
