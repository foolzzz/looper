// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkList } from "@/components/work-list";
import {
  clearWorkConversationMemory,
  createWorkConversationStore,
  WorkConversationStateProvider,
  workConversationKey,
} from "@/lib/use-work-conversation-state";
import {
  clearWorkPrefetchState,
  HOVER_PREFETCH_DELAY_MS,
  NEIGHBOR_PREFETCH_DELAY_MS,
} from "@/lib/work-prefetch";
import type { WorkTask } from "@/lib/work";

vi.mock("@/lib/use-projects", () => ({
  useProjects: () => ({ projects: [], projectsRoot: null, error: null }),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeTask(id: string, title: string): WorkTask {
  return {
    task_id: id,
    title,
    project_id: "p1",
    project_name: "Core",
    status: "running",
    group: "in_progress",
    last_activity_at: "2026-12-18T10:00:00Z",
    last_seq: 1,
    waiting_gates: 0,
    needs_you: false,
    unseen: false,
  };
}

describe("WorkList hover-dwell, pointerdown, and adjacent-neighbor prefetch", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: Array<{ url: string; body: Record<string, unknown> }>;

  beforeEach(() => {
    vi.useFakeTimers();
    clearWorkConversationMemory();
    clearWorkPrefetchState();
    localStorage.clear();
    sessionStorage.clear();
    calls = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url, body });
        if (url.includes("/tasks/work_list")) {
          const items = body.section === "open"
            ? [makeTask("t-1", "First task"), makeTask("t-2", "Second task"), makeTask("t-3", "Third task")]
            : [];
          return Response.json({ status: "ok", result: { items, next_cursor: null, counts: {} } });
        }
        if (url.includes("/tasks/detail")) {
          return Response.json({
            status: "ok",
            result: {
              task_id: body.task_id,
              name: `Detail ${body.task_id}`,
              status: "running",
              group: "in_progress",
              gates: [],
              steps: [],
            },
          });
        }
        if (url.includes("/operator_chat/messages")) {
          return Response.json({
            status: "ok",
            result: {
              messages: [
                { message_id: `msg-${body.session_id}`, role: "assistant", content: "Prefetched reply", created_at: "2026-12-18T10:00:00Z" },
              ],
              has_more: false,
              next_before: null,
              turn_state: "idle",
            },
          });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function flushMicrotasks() {
    for (let i = 0; i < 6; i += 1) {
      await act(async () => {
        await Promise.resolve();
      });
    }
  }

  it("fires zero prefetch requests on initial manager mount, triggers hover-dwell at 120ms (cancelled on scroll), and triggers pointerdown at 0ms", async () => {
    const store = createWorkConversationStore();
    await act(async () => {
      root.render(
        <WorkConversationStateProvider store={store}>
          <WorkList
            selection={{ kind: "manager" }}
            preferredProjectId={null}
            onOpenTask={vi.fn()}
            onOpenManager={vi.fn()}
            onFinder={vi.fn()}
            onFind={vi.fn()}
          />
        </WorkConversationStateProvider>,
      );
    });
    await flushMicrotasks();

    // Advance well past neighbor/hover timers on manager selection -> ZERO task prefetch calls!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    await flushMicrotasks();
    expect(calls.some((c) => c.url.includes("/tasks/detail"))).toBe(false);
    expect(calls.some((c) => c.url.includes("/operator_chat/messages"))).toBe(false);

    const link1 = host.querySelector<HTMLAnchorElement>('a[href="#work/task/t-1"]')!;
    const link2 = host.querySelector<HTMLAnchorElement>('a[href="#work/task/t-2"]')!;
    const scroller = host.querySelector<HTMLDivElement>('[aria-label="工作台任务"]')!;
    expect(link1).not.toBeNull();
    expect(link2).not.toBeNull();

    // Hovering then scrolling before 120ms cancels hover prefetch cleanly.
    act(() => {
      link1.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(HOVER_PREFETCH_DELAY_MS - 20);
    });
    act(() => {
      scroller.dispatchEvent(new Event("scroll"));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    await flushMicrotasks();
    expect(calls.some((c) => c.url.includes("/tasks/detail") && c.body.task_id === "t-1")).toBe(false);

    // Dwelling >= 120ms triggers prefetch and warms both task detail and chat history in store.
    act(() => {
      link1.dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(HOVER_PREFETCH_DELAY_MS);
    });
    await flushMicrotasks();
    expect(calls.some((c) => c.url.includes("/tasks/detail") && c.body.task_id === "t-1")).toBe(true);
    expect(store.cached(workConversationKey({ kind: "planner", taskId: "t-1" }))?.task?.task_id).toBe("t-1");
    expect(
      store.cached(workConversationKey({ kind: "task", taskId: "t-1", sessionId: "task-chat:t-1" }))?.messagesLoaded,
    ).toBe(true);

    // pointerdown triggers immediate 0ms prefetch on t-2 without waiting for 120ms timer.
    act(() => {
      link2.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    });
    await flushMicrotasks();
    expect(calls.some((c) => c.url.includes("/tasks/detail") && c.body.task_id === "t-2")).toBe(true);
    expect(store.cached(workConversationKey({ kind: "planner", taskId: "t-2" }))?.task?.task_id).toBe("t-2");
  });

  it("prefetches adjacent neighbor tasks in background 500ms after selecting a task", async () => {
    const store = createWorkConversationStore();
    await act(async () => {
      root.render(
        <WorkConversationStateProvider store={store}>
          <WorkList
            selection={{ kind: "task", taskId: "t-2" }}
            preferredProjectId={null}
            onOpenTask={vi.fn()}
            onOpenManager={vi.fn()}
            onFinder={vi.fn()}
            onFind={vi.fn()}
          />
        </WorkConversationStateProvider>,
      );
    });
    await flushMicrotasks();

    // Before 500ms: no neighbor prefetch yet.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(NEIGHBOR_PREFETCH_DELAY_MS - 50);
    });
    expect(calls.some((c) => c.url.includes("/tasks/detail"))).toBe(false);

    // At 500ms: neighbors t-1 and t-3 are warmed silently (selected t-2 is skipped).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    await flushMicrotasks();
    const prefetchedIds = calls
      .filter((c) => c.url.includes("/tasks/detail"))
      .map((c) => c.body.task_id);
    expect(prefetchedIds).toEqual(["t-1", "t-3"]);
    expect(store.cached(workConversationKey({ kind: "planner", taskId: "t-1" }))?.task?.task_id).toBe("t-1");
    expect(store.cached(workConversationKey({ kind: "planner", taskId: "t-3" }))?.task?.task_id).toBe("t-3");
  });
});
