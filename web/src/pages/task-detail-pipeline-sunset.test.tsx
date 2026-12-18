// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";
import type { TaskDetail } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function baseTask(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    task_id: "task-pipe-1",
    goal_id: "goal-pipe-1",
    planner_id: null,
    correlation_id: "",
    cost: null,
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
    name: "Autonomous Task",
    title: "Autonomous Task",
    requirement: "Deliver feature",
    status: "completed",
    group: "completed",
    phase: "completed",
    project_id: "proj-1",
    project_name: "Demo",
    work_dir: "/workspace/demo",
    config: {},
    origin_channel_id: "web",
    result_summary: null,
    error: null,
    fail_kind: null,
    task_budget_usd: null,
    own_budget_usd: null,
    created_at: "2026-12-18T10:00:00Z",
    updated_at: "2026-12-18T10:05:00Z",
    completed_at: null,
    attempt_ended_at: null,
    steps: [],
    agents: null,
    roles: [],
    builtin_role_stats: {
      worker: { steps: 0, runs: 0, passed: 0, failed: 0, cost_usd: 0, retries: 0 },
      reviewer: { steps: 0, runs: 0, passed: 0, failed: 0, cost_usd: 0, retries: 0 },
    } as never,
    gates: [],
    coordinator_mode: "employee",
    ...overrides,
  };
}

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 8; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function stubTaskFetch(task: TaskDetail) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/api/v1/tasks/detail")) {
      return new Response(JSON.stringify({ status: "ok", result: task }), { status: 200 });
    }
    if (url.endsWith("/api/v1/tasks/activity")) {
      return new Response(JSON.stringify({ status: "ok", result: { activity: [] } }), { status: 200 });
    }
    if (url.endsWith("/api/v1/tasks/conversation")) {
      return new Response(JSON.stringify({ status: "ok", result: { rows: [], has_more: false } }), { status: 200 });
    }
    if (url.includes("/api/v1/metrics/")) {
      return new Response(JSON.stringify({
        status: "error",
        error: { code: "not_found", message: `no POST ${url}` },
      }), { status: 404 });
    }
    if (url.includes("/runs")) {
      return new Response(JSON.stringify({ status: "ok", result: { runs: [] } }), { status: 200 });
    }
    if (url.endsWith("/api/v1/operator_chat/targets")) {
      return new Response(JSON.stringify({ status: "ok", result: { targets: [] } }), { status: 200 });
    }
    if (url.endsWith("/api/v1/project_admin/list")) {
      return new Response(JSON.stringify({ status: "ok", result: { projects: [] } }), { status: 200 });
    }
    return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
  }));
}

describe("TaskDetailPage Pipeline UI hiding & historical preservation", () => {
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("hides legacy Pipeline tab for employee tasks with zero steps", async () => {
    stubTaskFetch(baseTask({ coordinator_mode: "employee", steps: [] }));
    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-pipe-1" onBack={vi.fn()} />);
    });
    await settle();

    const tabLabels = [...host.querySelectorAll('[role="tab"]')].map((el) => el.textContent?.trim());
    expect(tabLabels).toContain("Overview");
    expect(tabLabels).toContain("Room");
    expect(tabLabels).not.toContain("Pipeline");
  });

  it("preserves read-only historical Pipeline tab when steps exist on an employee task", async () => {
    const taskWithSteps = baseTask({
      coordinator_mode: "employee",
      steps: [
        {
          id: "s1",
          step_key: "s1",
          instruction: "Historical step",
          status: "verified",
          depends_on: [],
          review: false,
          retries: 0,
        } as never,
      ],
    });
    stubTaskFetch(taskWithSteps);
    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-pipe-1" onBack={vi.fn()} />);
    });
    await settle();

    const tabLabels = [...host.querySelectorAll('[role="tab"]')].map((el) => el.textContent?.trim());
    expect(tabLabels).toContain("Pipeline");
  });

  it("preserves Pipeline tab for legacy planner tasks even with zero steps", async () => {
    stubTaskFetch(baseTask({ coordinator_mode: "planner", steps: [] }));
    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-pipe-1" onBack={vi.fn()} />);
    });
    await settle();

    const tabLabels = [...host.querySelectorAll('[role="tab"]')].map((el) => el.textContent?.trim());
    expect(tabLabels).toContain("Pipeline");
  });
});
