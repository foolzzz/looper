import { fetchChatHistory, fetchTaskDetail, type DbChatMessage } from "@/lib/api";
import type { WorkPaneMessage } from "@/components/work-conversation";
import { workConversationKey, type createWorkConversationStore } from "@/lib/use-work-conversation-state";

export const HOVER_PREFETCH_DELAY_MS = 120;
export const NEIGHBOR_PREFETCH_DELAY_MS = 500;
const PREFETCH_TTL_MS = 15_000;
const MAX_WARMED_ENTRIES = 64;

type WorkConversationStore = ReturnType<typeof createWorkConversationStore>;

const inFlightTasks = new Set<string>();
const warmedTasks = new Map<string, number>();

function recordWarmed(taskId: string, now: number): void {
  warmedTasks.delete(taskId);
  warmedTasks.set(taskId, now);
  while (warmedTasks.size > MAX_WARMED_ENTRIES) {
    const oldest = warmedTasks.keys().next();
    if (oldest.done) break;
    warmedTasks.delete(oldest.value);
  }
}

function toCachedMessages(rows: DbChatMessage[]): WorkPaneMessage[] {
  const out: WorkPaneMessage[] = [];
  for (const row of rows) {
    if (row.role === "user" || row.role === "assistant") {
      out.push({
        id: row.message_id,
        role: row.role,
        content: row.content,
        created_at: row.created_at,
      });
    }
  }
  return out;
}

export function clearWorkPrefetchState(): void {
  inFlightTasks.clear();
  warmedTasks.clear();
}

/**
 * Silently warms the in-memory WorkConversationStore cache (task detail + task chat history)
 * before the user clicks or navigates to a task. Strictly best-effort: never throws.
 */
export function prefetchWorkTask(
  store: WorkConversationStore,
  taskId: string,
  signal?: AbortSignal,
): Promise<void> {
  if (!taskId || signal?.aborted) return Promise.resolve();
  const now = Date.now();
  const lastWarmed = warmedTasks.get(taskId);
  if (lastWarmed !== undefined && now - lastWarmed < PREFETCH_TTL_MS) {
    return Promise.resolve();
  }
  if (inFlightTasks.has(taskId)) return Promise.resolve();

  const plannerKey = workConversationKey({ kind: "planner", taskId });
  const taskChatKey = workConversationKey({ kind: "task", taskId, sessionId: `task-chat:${taskId}` });
  const hasTaskDetail = Boolean(store.cached(plannerKey)?.task);
  const hasChatHistory = Boolean(store.cached(taskChatKey)?.messagesLoaded);
  if (hasTaskDetail && hasChatHistory) {
    recordWarmed(taskId, now);
    return Promise.resolve();
  }

  inFlightTasks.add(taskId);
  const jobs: Promise<void>[] = [];

  if (!hasTaskDetail) {
    jobs.push(
      fetchTaskDetail(taskId, signal)
        .then((task) => {
          if (signal?.aborted) return;
          if (task && task.task_id === taskId) {
            store.cache(plannerKey, { task });
          }
        })
        .catch(() => {
          // Best-effort prefetch never surfaces background errors.
        }),
    );
  }

  if (!hasChatHistory) {
    jobs.push(
      fetchChatHistory(`task-chat:${taskId}`, { signal })
        .then((page) => {
          if (signal?.aborted) return;
          if (page && Array.isArray(page.messages)) {
            store.cache(taskChatKey, { messages: toCachedMessages(page.messages) });
          }
        })
        .catch(() => {
          // Best-effort prefetch never surfaces background errors.
        }),
    );
  }

  return Promise.all(jobs).then(() => {
    inFlightTasks.delete(taskId);
    if (!signal?.aborted) {
      recordWarmed(taskId, Date.now());
    }
  });
}
