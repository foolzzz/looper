// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";
import type { TaskDetail } from "@/lib/api";
import { realtimeHub } from "@/lib/realtime-hub";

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

  it("renders Employee Execution Progress with Live Workers and direct Trace links in OverviewTab when steps are empty", async () => {
    const task = baseTask({ status: "running", group: "in_progress", phase: "executing", coordinator_mode: "employee", steps: [] });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/tasks/detail")) {
        return new Response(JSON.stringify({ status: "ok", result: task }), { status: 200 });
      }
      if (url.endsWith("/api/v1/live_workers/list")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            task_id: task.task_id,
            coordinator_mode: "employee",
            coordinator_session_key: "task-chat:task-pipe-1",
            workers: [
              {
                dispatch_id: "dw-be-1",
                task_id: task.task_id,
                manager_id: "manager",
                seat_key: "backend@w1",
                role_kind: "work",
                role_key: "backend",
                role_charter: "Own API",
                title: "Build API",
                state: "working",
                transport_mode: "duplex_chat",
                worktree_mode: "worktree",
                work_dir: "/workspace/demo",
                owned_paths: [],
                turn_count: 2,
                cached_input_tokens: 500,
                total_input_tokens: 1000,
                cache_hit_ratio: 0.5,
                review_mode: "async",
                review_verdict: null,
                last_reviewed_sha: null,
                fast_fix_rounds: 0,
                last_outcome: null,
                last_summary: "Implementing run tree API",
                files_modified: [],
                keep_open: true,
                idle_expires_at: null,
                created_at: "2026-12-18T10:01:00Z",
                updated_at: "2026-12-18T10:02:00Z",
                ended_at: null,
              },
            ],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/runs/for_task")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            runs: [
              {
                id: 77,
                role: "planner",
                agent_id: "task-manager-task-pipe-1",
                step_id: null,
                status: "running",
                created_at: "2026-12-18T10:00:10Z",
                runtime: { type: "claude-code", name: "Claude Code" },
                model: "opus",
                effort: null,
                profile: { name: "Default", source: "role" },
                task_role: null,
                kind: "coordinator",
                parent_record_id: null,
              },
            ],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/runs/tree")) {
        return new Response(JSON.stringify({ status: "ok", result: { task_id: task.task_id, nodes: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/activity")) {
        return new Response(JSON.stringify({ status: "ok", result: { activity: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/conversation")) {
        return new Response(JSON.stringify({ status: "ok", result: { rows: [], has_more: false } }), { status: 200 });
      }
      if (url.includes("/api/v1/metrics/")) {
        return new Response(JSON.stringify({ status: "error", error: { code: "not_found", message: "not found" } }), { status: 404 });
      }
      if (url.endsWith("/api/v1/operator_chat/targets")) {
        return new Response(JSON.stringify({ status: "ok", result: { targets: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/project_admin/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { projects: [] } }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-pipe-1" onBack={vi.fn()} />);
    });
    await settle();

    const summary = host.querySelector("[data-employee-execution-summary]");
    expect(summary).not.toBeNull();
    expect(summary?.textContent).toContain("backend@w1");
    expect(summary?.textContent).toContain("Implementing run tree API");
    expect(host.querySelector('[data-coordinator-trace-link]')?.getAttribute("href")).toBe(
      "#history/task-manager-task-pipe-1?task=task-pipe-1",
    );
    expect(host.querySelector('[data-overview-worker-trace="dw-be-1"]')?.getAttribute("href")).toBe(
      "#history/live-dw-be-1?task=task-pipe-1",
    );
    expect(host.textContent).not.toContain("No steps yet");

    // Clicking "Run tree & traces" jumps straight to the Run tree tab.
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-open-run-tree]")!.click();
    });
    await settle();
    const selectedTab = host.querySelector('[role="tab"][aria-selected="true"]');
    expect(selectedTab?.textContent?.trim()).toBe("Run tree");
  });

  it("shows active coordinator status in OverviewTab for employee tasks before any Live Workers spawn", async () => {
    stubTaskFetch(baseTask({ status: "running", group: "in_progress", phase: "executing", coordinator_mode: "employee", steps: [] }));
    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-pipe-1" onBack={vi.fn()} />);
    });
    await settle();

    const summary = host.querySelector("[data-employee-execution-summary]");
    expect(summary).not.toBeNull();
    expect(summary?.textContent).toContain("Employee Coordinator is actively working");
  });

  it("refreshes RunTree when live_worker.state or task.activity fires on an employee task even if cost.runs is unchanged", async () => {
    const task = baseTask({ status: "running", group: "in_progress", phase: "executing", coordinator_mode: "employee", steps: [] });
    let runTreeReads = 0;
    const listeners = new Map<string, Set<(topic: string, data: Record<string, unknown>) => void>>();
    const subSpy = vi.spyOn(realtimeHub, "subscribe").mockImplementation((topics, handler) => {
      for (const topic of topics) {
        if (!listeners.has(topic)) listeners.set(topic, new Set());
        listeners.get(topic)!.add(handler as (topic: string, data: Record<string, unknown>) => void);
      }
      return () => {
        for (const topic of topics) listeners.get(topic)?.delete(handler as (topic: string, data: Record<string, unknown>) => void);
      };
    });

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/tasks/detail")) {
        return new Response(JSON.stringify({ status: "ok", result: task }), { status: 200 });
      }
      if (url.endsWith("/api/v1/live_workers/list")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: { task_id: task.task_id, coordinator_mode: "employee", coordinator_session_key: null, workers: [] },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/runs/tree")) {
        runTreeReads += 1;
        return new Response(JSON.stringify({ status: "ok", result: { task_id: task.task_id, nodes: [] } }), { status: 200 });
      }
      if (url.includes("/runs")) {
        return new Response(JSON.stringify({ status: "ok", result: { runs: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/activity")) {
        return new Response(JSON.stringify({ status: "ok", result: { activity: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/conversation")) {
        return new Response(JSON.stringify({ status: "ok", result: { rows: [], has_more: false } }), { status: 200 });
      }
      if (url.includes("/api/v1/metrics/")) {
        return new Response(JSON.stringify({ status: "error", error: { code: "not_found", message: "not found" } }), { status: 404 });
      }
      if (url.endsWith("/api/v1/operator_chat/targets")) {
        return new Response(JSON.stringify({ status: "ok", result: { targets: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/project_admin/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { projects: [] } }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    try {
      await act(async () => {
        root.render(<TaskDetailRoute taskId="task-pipe-1" tab="run-tree" onTab={vi.fn()} onBack={vi.fn()} />);
      });
      await settle();
      expect(runTreeReads).toBe(1);

      await act(async () => {
        for (const fn of listeners.get("task.activity") ?? []) {
          fn("task.activity", { task_id: "task-pipe-1", seq: 4 });
        }
      });
      await settle();
      expect(runTreeReads).toBe(2);
    } finally {
      subSpy.mockRestore();
    }
  });

  it("shows an actionable error alert and neutral KPI placeholder when listLiveWorkers fails instead of claiming 0 workers or handled directly", async () => {
    const task = baseTask({ status: "completed", group: "completed", phase: "completed", coordinator_mode: "employee", steps: [] });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/tasks/detail")) {
        return new Response(JSON.stringify({ status: "ok", result: task }), { status: 200 });
      }
      if (url.endsWith("/api/v1/live_workers/list")) {
        return new Response(
          JSON.stringify({ status: "error", error: { code: "unavailable", message: "Live workers database unavailable" } }),
          { status: 503 },
        );
      }
      if (url.includes("/runs")) {
        return new Response(JSON.stringify({ status: "ok", result: { runs: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/activity")) {
        return new Response(JSON.stringify({ status: "ok", result: { activity: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/conversation")) {
        return new Response(JSON.stringify({ status: "ok", result: { rows: [], has_more: false } }), { status: 200 });
      }
      if (url.includes("/api/v1/metrics/")) {
        return new Response(JSON.stringify({ status: "error", error: { code: "not_found", message: "not found" } }), { status: 404 });
      }
      if (url.endsWith("/api/v1/operator_chat/targets")) {
        return new Response(JSON.stringify({ status: "ok", result: { targets: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/project_admin/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { projects: [] } }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-pipe-1" onBack={vi.fn()} />);
    });
    await settle();

    const alert = host.querySelector('[data-employee-workers-error][role="alert"]');
    expect(alert).not.toBeNull();
    expect(alert?.textContent).toContain("Live workers database unavailable");
    expect(host.querySelector("[data-employee-execution-summary]")?.textContent).not.toContain("Handled directly");
    const kpi = host.querySelector("[data-overview-workers-kpi]");
    expect(kpi?.textContent).toContain("–");
    expect(kpi?.textContent).not.toContain("0 workers");
  });
});
