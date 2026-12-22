/** Pure route helpers for `#history` links so `App.tsx` can stay decoupled from the lazy `AgentHistoryPage` chunk. */

export const HISTORY_ROLES = ["manager", "planner", "worker", "reviewer", "processor"] as const;
export type HistoryRole = (typeof HISTORY_ROLES)[number];

export function isHistoryRole(role: string): role is HistoryRole {
  return (HISTORY_ROLES as readonly string[]).includes(role);
}

/** One agent's history, or, with no agent id, History filtered to a role (`#history?role=<role>`). */
export function historyHref(agentId: string, taskId?: string | null, role?: HistoryRole | null): string {
  const params: string[] = [];
  if (taskId) params.push(`task=${encodeURIComponent(taskId)}`);
  if (role) params.push(`role=${encodeURIComponent(role)}`);
  const query = params.join("&");
  return `#history${agentId ? `/${encodeURIComponent(agentId)}` : ""}${query ? `?${query}` : ""}`;
}
