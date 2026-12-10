import { fetchTaskDetail, isActiveTask } from "@/lib/api";

export const STOP_WAIT_POLL_MS = 200;
export const STOP_WAIT_MAX_POLLS = 25;

async function sleepAbortable(ms: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return false;
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve(true);
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

/** Poll `fetchTaskDetail` until the task is no longer active; returns false on timeout or abort. */
export async function waitForTaskInactive(
  taskId: string,
  signal: AbortSignal,
  { pollMs = STOP_WAIT_POLL_MS, maxPolls = STOP_WAIT_MAX_POLLS }: { pollMs?: number; maxPolls?: number } = {},
): Promise<boolean> {
  for (let attempt = 0; attempt < maxPolls; attempt += 1) {
    if (signal.aborted) return false;
    const detail = await fetchTaskDetail(taskId, signal);
    if (signal.aborted) return false;
    if (!isActiveTask(detail)) return true;
    if (!(await sleepAbortable(pollMs, signal))) return false;
  }
  if (signal.aborted) return false;
  const detail = await fetchTaskDetail(taskId, signal);
  return !signal.aborted && !isActiveTask(detail);
}
