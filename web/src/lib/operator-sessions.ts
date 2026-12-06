import { callV1 } from "@/lib/v1";

/** An operator-created dashboard session's thread id: `op-` followed by 32 hex characters. */
export const OPERATOR_THREAD_RE = /^op-[0-9a-f]{32}$/;

export function isOperatorThread(threadId: string): boolean {
  return OPERATOR_THREAD_RE.test(threadId);
}

/** One row of `manager_sessions.list` for an operator session. */
export interface OperatorSessionRow {
  key: string;
  kind: "operator";
  name: string;
  resident: boolean;
  last_active_at: string | null;
  context_tokens: number | null;
  cost_usd: number | null;
  scope: { id: string; version: number; audience: "operator" | "shared" } | null;
  retired: boolean;
  session_id: string;
  state: "active" | "archived";
  profile_id: string | null;
  created_at: string;
  name_updated_at: string | null;
  archived_at: string | null;
}

/** The other rows `manager_sessions.list` returns; operator rows carry the extra registry fields. */
export interface ManagerSessionRow {
  key: string;
  kind: "main" | "group" | "dm";
  name: string;
  resident: boolean;
  last_active_at: string | null;
  context_tokens: number | null;
  cost_usd: number | null;
  scope?: { id: string; version: number; audience: "operator" | "shared" } | null;
  retired?: boolean;
}

export interface ManagerSessionList {
  routing_enabled: boolean;
  group_turns_isolated?: boolean;
  group_isolation_reason?: string | null;
  sessions: Array<ManagerSessionRow | OperatorSessionRow>;
}

export function isOperatorRow(row: ManagerSessionRow | OperatorSessionRow): row is OperatorSessionRow {
  return row.kind === "operator";
}

/** The rename operation's result: the updated row plus the name it had before. */
export type RenamedOperatorSession = OperatorSessionRow & { previous_name: string };

async function call<T extends object>(path: string, body: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  const result = await callV1<T>(path, body, signal ? { signal } : undefined);
  // A 202 confirmation never applies to these registry operations (confirms=False).
  if ("status" in result) throw new Error("The server asked for a confirmation this client does not handle.");
  return result as T;
}

/** List the default Manager's sessions, including every operator session (active and archived). */
export function listManagerSessions(signal?: AbortSignal): Promise<ManagerSessionList> {
  return call<ManagerSessionList>("/api/v1/manager_sessions/list", {}, signal);
}

/** Create a named operator session, optionally pinned to an Agent Profile. */
export function createOperatorSession(
  name: string,
  profileId: string | null = null,
  signal?: AbortSignal,
): Promise<OperatorSessionRow> {
  return call<OperatorSessionRow>("/api/v1/manager_sessions/create", { name, profile_id: profileId }, signal);
}

/** Rename an operator session (works in both states); the result carries its previous name. */
export function renameOperatorSession(
  sessionId: string,
  name: string,
  signal?: AbortSignal,
): Promise<RenamedOperatorSession> {
  return call<RenamedOperatorSession>("/api/v1/manager_sessions/rename", { session_id: sessionId, name }, signal);
}

/** Archive an operator session: its process stops and its history is kept. */
export function archiveOperatorSession(sessionId: string, signal?: AbortSignal): Promise<OperatorSessionRow> {
  return call<OperatorSessionRow>("/api/v1/manager_sessions/archive", { session_id: sessionId }, signal);
}

/** Restore an archived operator session. */
export function restoreOperatorSession(sessionId: string, signal?: AbortSignal): Promise<OperatorSessionRow> {
  return call<OperatorSessionRow>("/api/v1/manager_sessions/restore", { session_id: sessionId }, signal);
}
