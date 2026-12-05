// @vitest-environment happy-dom
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const NOTE = "规划在 Planner 的模型请求上限（max_turns）处暂停";

function detail(failKind: string | null) {
  return {
    task_id: "task-a", name: "task-a", requirement: "Build the A parser.", goal_id: "", status: "stopped",
    group: "attention", phase: "stopped", planner_id: null, correlation_id: "", created_at: "2026-10-17T08:00:00Z",
    updated_at: "2026-10-17T08:01:00Z", completed_at: null, project_id: "p1", project_name: "P",
    attempt_ended_at: "2026-10-17T08:01:00Z",
    work_dir: "/w", cost: null, schedule_id: null, schedule_name: null, continues_schedule_session: false, config: {},
    origin_channel_id: "", result_summary: "## Why it ended\nPlanning paused", error: null, fail_kind: failKind,
    task_budget_usd: null, own_budget_usd: null,
    steps: [], journal: [], progress: [], gates: [], roles: [], builtin_role_stats: null, agents: null,
    requirement_versions: [], supplements: [], manager_actions: [], profile_overrides: {},
  };
}

describe("a task stopped at the Planner's model-request limit", () => {
  let container: HTMLDivElement;
  let root: Root;
  let failKind: string | null = null;

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const body = url === "/api/v1/tasks/detail" ? { status: "ok", result: detail(failKind) }
        : url === "/api/v1/tasks/activity" ? { status: "ok", result: { activity: [] } }
        : url === "/api/v1/tasks/conversation" ? { status: "ok", result: { rows: [], has_more: false } }
        : url.endsWith("/projects") ? { projects: [] } : {};
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const show = async () => {
    await act(async () => root.render(<TaskDetailRoute taskId="task-a" onBack={() => {}} />));
    for (let i = 0; i < 5; i++) await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
  };

  it("says planning paused there and how to continue, next to Start", async () => {
    failKind = "planner_request_cap";
    await show();
    const note = [...container.querySelectorAll('[role="status"]')].find((el) => el.textContent?.includes(NOTE));
    expect(note?.textContent).toContain("点 Start");
    expect(note?.textContent).toContain("max_turns");
    expect([...container.querySelectorAll("button")].some((b) => b.textContent?.trim() === "Start")).toBe(true);
  });

  it("says nothing of it for a task the user stopped", async () => {
    failKind = null;
    await show();
    expect(container.textContent).not.toContain(NOTE);
  });
});
