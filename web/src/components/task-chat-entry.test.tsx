// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { TaskChatEntry } from "@/components/task-chat-entry";
import { ConversationTab, employeePhaseBadge } from "@/pages/task-detail";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    fetchChatHistory: vi.fn(),
    fetchTaskConversation: vi.fn(),
    watchChat: vi.fn(),
  };
});

import * as api from "@/lib/api";

beforeAll(() => {
  (globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(() => {
  vi.clearAllMocks();
  document.body.innerHTML = "";
});

function makeWorker(overrides: Partial<LiveWorkerSummary> = {}): LiveWorkerSummary {
  return {
    dispatch_id: "lw-1",
    task_id: "task-emp-1",
    manager_id: "manager",
    seat_key: "w1",
    role_kind: "work",
    role_key: "w1",
    role_charter: "",
    title: "w1",
    state: "idle",
    transport_mode: "duplex_chat",
    worktree_mode: "shared",
    work_dir: "/tmp/ws",
    owned_paths: [],
    turn_count: 1,
    cached_input_tokens: 0,
    total_input_tokens: 0,
    cache_hit_ratio: 0,
    last_outcome: "succeeded",
    last_summary: "ok",
    last_error: null,
    created_at: "2026-12-19T05:00:00Z",
    updated_at: "2026-12-19T05:01:00Z",
    ...overrides,
  } as LiveWorkerSummary;
}

describe("TaskChatEntry employee mode", () => {
  it("enables direct navigation to #work/task/<id> for employee-mode tasks even without a running Planner target", async () => {
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);

    await act(async () => {
      root.render(
        <TaskChatEntry
          taskId="task-emp-1"
          availability={{ targets: [] }}
          coordinatorMode="employee"
        />,
      );
    });

    const link = host.querySelector("a");
    expect(link).not.toBeNull();
    expect(link?.getAttribute("href")).toBe("#work/task/task-emp-1");
    expect(host.textContent).not.toContain("仅规划者运行中的任务可发起对话");

    await act(async () => {
      root.unmount();
    });
  });

  it("keeps planner-mode tasks disabled when no running planner target exists", async () => {
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);

    await act(async () => {
      root.render(
        <TaskChatEntry
          taskId="task-plan-1"
          availability={{ targets: [] }}
          coordinatorMode="planner"
        />,
      );
    });

    expect(host.querySelector("a")).toBeNull();
    expect(host.querySelector('[aria-disabled="true"]')).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });
});

describe("employeePhaseBadge", () => {
  const txEn = (_zh: string, en: string) => en;

  it("returns null for waiting_user and awaiting_budget so it does not contradict the primary status badge", () => {
    expect(employeePhaseBadge({ task_id: "t1", status: "waiting_user", phase: "pending", waits: [] }, [], txEn)).toBeNull();
    expect(employeePhaseBadge({ task_id: "t1", status: "awaiting_budget", phase: "coordinating", waits: [] }, [], txEn)).toBeNull();
  });

  it("renders non-spinning wait phase when status is waiting", () => {
    const html = renderToStaticMarkup(
      employeePhaseBadge(
        { task_id: "t1", status: "waiting", phase: "working", waits: [] },
        [],
        txEn,
      ),
    );
    expect(html).toContain("Waiting");
    expect(html).not.toContain("animate-spin");
  });

  it("scopes workers by task_id and shows Coordinating when phase is working with idle/released seats", () => {
    const otherTaskWorker = makeWorker({ task_id: "task-other", state: "working" });
    const idleOwnWorker = makeWorker({ task_id: "t1", state: "idle" });

    const html = renderToStaticMarkup(
      employeePhaseBadge(
        { task_id: "t1", status: "executing", phase: "working", waits: [] },
        [otherTaskWorker, idleOwnWorker],
        txEn,
      ),
    );
    expect(html).toContain("Coordinating");
    expect(html).not.toContain("1 working");
    expect(html).not.toContain("Waking coordinator");
  });

  it("counts running workers for the current task only", () => {
    const html = renderToStaticMarkup(
      employeePhaseBadge(
        { task_id: "t1", status: "executing", phase: "working", waits: [] },
        [
          makeWorker({ dispatch_id: "lw-1", task_id: "t1", state: "working" }),
          makeWorker({ dispatch_id: "lw-2", task_id: "t1", state: "starting" }),
          makeWorker({ dispatch_id: "lw-3", task_id: "task-other", state: "working" }),
        ],
        txEn,
      ),
    );
    expect(html).toContain("2 working");
  });
});

describe("TaskDetail ConversationTab employee mode", () => {
  it("loads task-chat:<taskId> history, streams real watchChat messages, and cleans up on task switch", async () => {
    vi.mocked(api.fetchChatHistory).mockResolvedValue({
      messages: [
        {
          message_id: "m1",
          role: "assistant",
          content: "Dispatched two workers.",
          channel: "web",
          created_at: "2026-12-19T05:10:00Z",
        },
      ],
      has_more: false,
      next_before: null,
    });
    vi.mocked(api.fetchTaskConversation).mockResolvedValue({ events: [], hasMore: false });

    const stopWatch = vi.fn();
    let onWatchMessage: ((msg: api.DbChatMessage) => void) | undefined;
    vi.mocked(api.watchChat).mockImplementation((_sessionId, cb) => {
      onWatchMessage = cb;
      return stopWatch;
    });

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);

    await act(async () => {
      root.render(<ConversationTab taskId="task-emp-2" isEmployeeTask managerId="manager" />);
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(api.fetchChatHistory).toHaveBeenCalledWith(
      "task-chat:task-emp-2",
      expect.objectContaining({ limit: 100, managerId: "manager" }),
    );
    expect(api.watchChat).toHaveBeenCalledWith("task-chat:task-emp-2", expect.any(Function), "manager");
    expect(host.textContent).toContain("Dispatched two workers.");

    // Push a live watchChat message matching the real OperatorChatMessage payload (no session_id field).
    await act(async () => {
      onWatchMessage?.({
        message_id: "m2",
        role: "assistant",
        content: "Both workers completed.",
        channel: "web",
        created_at: "2026-12-19T05:12:00Z",
      });
    });

    expect(host.textContent).toContain("Both workers completed.");

    // Unmount and confirm watchChat cleanup runs and late callbacks are ignored.
    const staleCb = onWatchMessage;
    await act(async () => {
      root.unmount();
    });
    expect(stopWatch).toHaveBeenCalledTimes(1);
    staleCb?.({
      message_id: "m3",
      role: "assistant",
      content: "Late message after unmount",
      channel: "web",
      created_at: "2026-12-19T05:13:00Z",
    });
  });

  it("renders an actionable alert with Retry on fetch error without overlapping empty-state text", async () => {
    vi.mocked(api.fetchChatHistory)
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce({
        messages: [
          {
            message_id: "m-recovered",
            role: "assistant",
            content: "Recovered conversation.",
            channel: "web",
            created_at: "2026-12-19T05:15:00Z",
          },
        ],
        has_more: false,
        next_before: null,
      });
    vi.mocked(api.watchChat).mockReturnValue(() => {});

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);

    await act(async () => {
      root.render(<ConversationTab taskId="task-err-1" isEmployeeTask managerId="manager" />);
    });
    await act(async () => {
      await Promise.resolve();
    });

    const alert = host.querySelector('[role="alert"]');
    expect(alert).not.toBeNull();
    expect(alert?.textContent).toContain("network down");
    expect(host.textContent).not.toContain("暂无对话记录");
    expect(host.textContent).not.toContain("No conversation for this task yet");

    const retryBtn = alert?.querySelector("button");
    expect(retryBtn).not.toBeNull();
    await act(async () => {
      retryBtn?.click();
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(host.textContent).toContain("Recovered conversation.");

    await act(async () => {
      root.unmount();
    });
  });
});
