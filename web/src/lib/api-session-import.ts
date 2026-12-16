import { callV1, V1Error } from "@/lib/v1";

export type CliSessionProvider = "claude-code" | "codex" | "agy" | "pi" | "grok";

export const CLI_SESSION_PROVIDERS: readonly {
  id: CliSessionProvider;
  label: string;
}[] = [
  { id: "claude-code", label: "Claude Code" },
  { id: "codex", label: "Codex" },
  { id: "agy", label: "Agy" },
  { id: "pi", label: "Pi" },
  { id: "grok", label: "Grok" },
];

export interface ImportableCliSession {
  provider: CliSessionProvider;
  provider_label: string;
  external_id: string;
  title: string;
  first_prompt_preview: string;
  last_prompt_preview: string;
  cwd: string;
  cwd_exists: boolean;
  git_branch: string;
  matched_project_id: string | null;
  matched_project_name: string | null;
  estimated_messages: number;
  last_activity_at: string;
  file_size_bytes: number;
  imported_session_id: string | null;
}

export interface ListImportableSessionsRequest {
  providers?: CliSessionProvider[];
  project_id?: string | null;
  cwd?: string | null;
  query?: string | null;
  include_ephemeral?: boolean;
  limit?: number;
}

export interface ListImportableSessionsResult {
  sessions: ImportableCliSession[];
  provider_counts: Partial<Record<CliSessionProvider, number>>;
}

export interface ImportCliSessionRequest {
  provider: CliSessionProvider;
  external_id: string;
  manager?: string;
  title?: string | null;
  profile_id?: string | null;
  force_new?: boolean;
}

export interface ImportCliSessionResult {
  session_id: string;
  manager: string;
  title: string;
  imported_count: number;
  already_imported: boolean;
  cwd: string;
  cwd_exists: boolean;
}

export const OPEN_IMPORT_SESSION_EVENT = "looper:open-import-session";

export function dispatchOpenImportSession(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(OPEN_IMPORT_SESSION_EVENT));
  }
}

async function request<T>(action: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const result = await callV1<T>(`/api/v1/session_import/${action}`, body, { signal });
  if (result && typeof result === "object" && "status" in result) {
    throw new V1Error(202, "unavailable", "Operation requires confirmation.");
  }
  return result as T;
}

export async function listImportableSessions(
  body: ListImportableSessionsRequest = {},
  signal?: AbortSignal,
): Promise<ListImportableSessionsResult> {
  const payload: Record<string, unknown> = {};
  if (body.providers && body.providers.length > 0) payload.providers = body.providers;
  if (body.project_id) payload.project_id = body.project_id;
  if (body.cwd) payload.cwd = body.cwd;
  if (body.query?.trim()) payload.query = body.query.trim();
  if (body.include_ephemeral) payload.include_ephemeral = true;
  if (typeof body.limit === "number") payload.limit = body.limit;
  return request<ListImportableSessionsResult>("list", payload, signal);
}

export async function importCliSession(
  body: ImportCliSessionRequest,
  signal?: AbortSignal,
): Promise<ImportCliSessionResult> {
  const payload: Record<string, unknown> = {
    provider: body.provider,
    external_id: body.external_id,
  };
  if (body.manager) payload.manager = body.manager;
  if (body.title?.trim()) payload.title = body.title.trim();
  if (body.profile_id) payload.profile_id = body.profile_id;
  if (body.force_new) payload.force_new = true;
  return request<ImportCliSessionResult>("import_session", payload, signal);
}
