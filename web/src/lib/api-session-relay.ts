import { callV1, V1Error } from "@/lib/v1";
import type { TaskFileEntry, TaskFileWriteResponse } from "@/lib/api";
import type { CliSessionProvider } from "@/lib/api-session-import";

export interface SessionLinkResult {
  linked: boolean;
  session_id: string;
  provider: CliSessionProvider | null;
  provider_label: string | null;
  external_id: string | null;
  cwd: string | null;
  cwd_exists: boolean;
  imported_count: number;
  upstream_total_count: number;
  has_upstream_updates: boolean;
  resume_command: string | null;
}

export interface SyncImportedSessionResult {
  session_id: string;
  provider: CliSessionProvider;
  external_id: string;
  appended_count: number;
  total_count: number;
}

export interface PrepareCliHandoffRequest {
  session_id: string;
  provider: CliSessionProvider;
  cwd?: string | null;
  project_id?: string | null;
}

export interface PrepareCliHandoffResult {
  session_id: string;
  provider: CliSessionProvider;
  provider_label: string;
  cwd: string;
  cwd_exists: boolean;
  command: string;
  handoff_path: string;
  handoff_prompt: string;
  is_native_resume: boolean;
}

export interface ProjectFileTreeResponse {
  project_id: string;
  kind: "ok" | "unavailable";
  entries: TaskFileEntry[];
  truncated: boolean;
  reason: "workspace_missing" | "io_error" | null;
}

export interface ProjectFileReadResponse {
  project_id: string;
  kind: "ok" | "unavailable";
  path: string;
  encoding: "utf-8" | "base64" | null;
  mime_type: string | null;
  content: string;
  size: number;
  truncated: boolean;
  binary: boolean;
  sha256?: string | null;
  reason: "workspace_missing" | "not_found" | "not_a_file" | "io_error" | null;
}

async function requestV1<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const result = await callV1<T>(path, body, { signal });
  if (result && typeof result === "object" && "status" in result) {
    throw new V1Error(202, "unavailable", "Operation requires confirmation.");
  }
  return result as T;
}

export async function getSessionLink(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionLinkResult> {
  return requestV1<SessionLinkResult>(
    "/api/v1/session_import/get_session_link",
    { session_id: sessionId },
    signal,
  );
}

export async function syncImportedSession(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SyncImportedSessionResult> {
  return requestV1<SyncImportedSessionResult>(
    "/api/v1/session_import/sync_session",
    { session_id: sessionId },
    signal,
  );
}

export async function prepareCliHandoff(
  body: PrepareCliHandoffRequest,
  signal?: AbortSignal,
): Promise<PrepareCliHandoffResult> {
  const payload: Record<string, unknown> = {
    session_id: body.session_id,
    provider: body.provider,
  };
  if (body.cwd?.trim()) payload.cwd = body.cwd.trim();
  if (body.project_id?.trim()) payload.project_id = body.project_id.trim();
  return requestV1<PrepareCliHandoffResult>(
    "/api/v1/session_import/prepare_cli_handoff",
    payload,
    signal,
  );
}

export async function fetchProjectFilesList(
  projectId: string,
  maxEntries = 500,
  signal?: AbortSignal,
): Promise<ProjectFileTreeResponse> {
  return requestV1<ProjectFileTreeResponse>(
    "/api/v1/projects/files_list",
    { project_id: projectId, max_entries: maxEntries },
    signal,
  );
}

export async function fetchProjectFileRead(
  projectId: string,
  path: string,
  maxBytes?: number,
  signal?: AbortSignal,
): Promise<ProjectFileReadResponse> {
  const body: Record<string, unknown> = { project_id: projectId, path };
  if (typeof maxBytes === "number") body.max_bytes = maxBytes;
  return requestV1<ProjectFileReadResponse>("/api/v1/projects/file_read", body, signal);
}

export async function writeProjectFile(
  projectId: string,
  path: string,
  content: string,
  expectedSha256: string,
  signal?: AbortSignal,
): Promise<TaskFileWriteResponse> {
  return requestV1<TaskFileWriteResponse>(
    "/api/v1/projects/file_write",
    {
      project_id: projectId,
      path,
      content,
      expected_sha256: expectedSha256,
    },
    signal,
  );
}
