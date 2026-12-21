// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearTaskAgentsCache,
  TaskAgentsToggleButton,
  TaskAgentsTree,
  workTaskAgentHref,
} from "@/components/work-task-agents";
import { WorkTaskLink } from "@/components/work-row";
import { WorkPage } from "@/pages/work";
import { useProjects } from "@/lib/use-projects";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import type { WorkTask } from "@/lib/work";

vi.mock("@/lib/use-projects", () => ({ useProjects: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function makeWorker(overrides: Partial<LiveWorkerSummary> & Pick<LiveWorkerSummary, "dispatch_id" | "seat_key">): LiveWorkerSummary {
  return {
    task_id: "task-exp-1",
    manager_id: "manager-ops",
    role_kind: "work",
    role_key: "backend",
    role_charter: "",
    title: "Investigate",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "shared",
    work_dir: "/repo",
    owned_paths: [],
    turn_count: 2,
    cached_input_tokens: 0,
    total_input_tokens: 0,
    cache_hit_ratio: 0,
    review_mode: "on_demand",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: null,
    last_summary: null,
    files_modified: [],
    keep_open: true,
    idle_expires_at: null,
    created_at: "2026-12-21T00:00:00Z",
    updated_at: "2026-12-21T00:01:00Z",
    ended_at: null,
    ...overrides,
  };
}

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  clearTaskAgentsCache();
  vi.mocked(useProjects).mockReturnValue({
    projects: [],
    projectsRoot: "",
    error: "",
    reload: vi.fn(),
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("TaskAgentsTree and per-task expandable agents", () => {
  it("builds direct #work/task/... hrefs for coordinator, live worker, and step agent targets", () => {
    expect(workTaskAgentHref("task-1")).toBe("#work/task/task-1");
    expect(workTaskAgentHref("task-1", { kind: "coordinator" })).toBe("#work/task/task-1");
    expect(workTaskAgentHref("task-1", { kind: "live_worker", dispatchId: "lw-abc" })).toBe(
      "#work/task/task-1/agent/live-lw-abc",
    );
    expect(workTaskAgentHref("task-1", { kind: "step_agent", agentId: "worker-step-1" })).toBe(
      "#work/task/task-1/agent/worker-step-1",
    );
  });

  it("fires zero network calls while collapsed and lazily loads coordinator + live workers on expand", async () => {
    const calls: string[] = [];
    const neonWorker = makeWorker({ dispatch_id: "lw-neon", seat_key: "lane_neon", state: "working" });
    const shadowReviewer = makeWorker({
      dispatch_id: "lw-rev",
      seat_key: "reviewer@review",
      role_kind: "review",
      role_key: "reviewer",
      review_mode: "async",
      state: "idle",
    });

    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(String(url));
      if (String(url).includes("/live_workers/list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-exp-1",
            coordinator_mode: "employee",
            coordinator_session_key: "task:web:task-exp-1",
            workers: [neonWorker, shadowReviewer],
          },
        });
      }
      if (String(url).includes("/tasks/detail")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-exp-1",
            status: "running",
            coordinator_mode: "employee",
            manager_id: "manager-ops",
            manager_name: "Ops Lead",
            steps: [],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({ status: "ok", result: { targets: [] } });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const task: WorkTask = {
      task_id: "task-exp-1",
      title: "Inspect queue lag",
      project_id: "proj-1",
      project_name: "Core",
      status: "running",
      group: "in_progress",
      last_activity_at: "2026-12-21T00:00:00Z",
      last_seq: 1,
      waiting_gates: 0,
      needs_you: false,
      unseen: false,
    };

    const onSelectCoordinator = vi.fn();
    const onSelectLiveWorker = vi.fn();

    await act(async () => {
      root.render(
        <WorkTaskLink
          task={task}
          current
          selectedLiveWorkerDispatchId="lw-neon"
          onActivate={vi.fn()}
          onSelectCoordinator={onSelectCoordinator}
          onSelectLiveWorker={onSelectLiveWorker}
        />,
      );
    });
    await settle();

    // Collapsed by default: zero fetches.
    expect(calls).toEqual([]);
    expect(host.querySelector('[data-task-agents-tree="task-exp-1"]')).toBeNull();

    const toggle = host.querySelector<HTMLButtonElement>('[data-task-agents-toggle="task-exp-1"]')!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    await act(async () => {
      toggle.click();
    });
    await settle();

    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(calls.some((u) => u.includes("/live_workers/list"))).toBe(true);

    const tree = host.querySelector('[data-task-agents-tree="task-exp-1"]')!;
    expect(tree).not.toBeNull();

    const coordinatorLink = tree.querySelector<HTMLAnchorElement>('[data-task-agent-kind="coordinator"]')!;
    expect(coordinatorLink.textContent).toContain("Ops Lead");
    expect(coordinatorLink.getAttribute("aria-current")).toBeNull();

    const neonLink = tree.querySelector<HTMLAnchorElement>('[data-live-worker-seat="lane_neon"]')!;
    expect(neonLink.getAttribute("aria-current")).toBe("true");
    expect(neonLink.getAttribute("href")).toBe("#work/task/task-exp-1/agent/live-lw-neon");

    const revLink = tree.querySelector<HTMLAnchorElement>('[data-live-worker-seat="reviewer@review"]')!;
    expect(revLink.textContent).toContain("跟审");
    expect(revLink.textContent).toContain("待命");

    await act(async () => {
      revLink.click();
    });
    expect(onSelectLiveWorker).toHaveBeenCalledWith(
      "task-exp-1",
      expect.objectContaining({ dispatch_id: "lw-rev", seat_key: "reviewer@review" }),
    );

    await act(async () => {
      coordinatorLink.click();
    });
    expect(onSelectCoordinator).toHaveBeenCalledWith("task-exp-1");
  });

  it("renders Planner + step worker/reviewer agents for legacy planner tasks and triggers onSelectStepAgent", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/live_workers/list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-plan-1",
            coordinator_mode: "planner",
            coordinator_session_key: null,
            workers: [],
          },
        });
      }
      if (String(url).includes("/tasks/detail")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-plan-1",
            status: "completed",
            coordinator_mode: "planner",
            steps: [{ id: "s1", step_key: "build", status: "verified" }],
          },
        });
      }
      if (String(url).includes("/operator_chat/targets")) {
        return Response.json({
          status: "ok",
          result: {
            targets: [
              { id: "planner-task-plan-1", kind: "planner", name: "Planner", task_id: "task-plan-1", can_send: false },
              { id: "worker-w1", kind: "worker", name: "Worker #1", task_id: "task-plan-1", step_key: "build", can_send: false },
              { id: "reviewer-r1", kind: "reviewer", name: "Reviewer #1", task_id: "task-plan-1", step_key: "build", can_send: false },
            ],
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onSelectStepAgent = vi.fn();

    await act(async () => {
      root.render(
        <TaskAgentsTree
          taskId="task-plan-1"
          expanded
          isCurrentTask
          selectedTaskAgentId="worker-w1"
          onSelectStepAgent={onSelectStepAgent}
        />,
      );
    });
    await settle();

    const tree = host.querySelector('[data-task-agents-tree="task-plan-1"]')!;
    expect(tree.querySelector('[data-task-agent-kind="coordinator"]')?.textContent).toContain("规划者");
    const workerLink = tree.querySelector<HTMLAnchorElement>('[data-step-agent-id="worker-w1"]')!;
    expect(workerLink.getAttribute("aria-current")).toBe("true");
    const reviewerLink = tree.querySelector<HTMLAnchorElement>('[data-step-agent-id="reviewer-r1"]')!;
    expect(reviewerLink.textContent).toContain("评审");

    await act(async () => {
      reviewerLink.click();
    });
    expect(onSelectStepAgent).toHaveBeenCalledWith("task-plan-1", "reviewer-r1");
  });

  it("shows empty notice for unstarted drafts and recovers from fetch error via Retry", async () => {
    let shouldFail = true;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (shouldFail) {
        return Response.json(
          { status: "error", error: { code: "unavailable", message: "Backend temporarily unavailable" } },
          { status: 503 },
        );
      }
      if (String(url).includes("/live_workers/list")) {
        return Response.json({
          status: "ok",
          result: { task_id: "task-draft-1", coordinator_mode: "employee", coordinator_session_key: null, workers: [] },
        });
      }
      if (String(url).includes("/tasks/detail")) {
        return Response.json({
          status: "ok",
          result: { task_id: "task-draft-1", status: "draft", coordinator_mode: "employee", steps: [] },
        });
      }
      return Response.json({ status: "ok", result: { targets: [] } });
    }));

    await act(async () => {
      root.render(<TaskAgentsTree taskId="task-draft-1" expanded taskStatusHint="draft" />);
    });
    await settle();

    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Backend temporarily unavailable");

    shouldFail = false;
    const retryBtn = Array.from(host.querySelectorAll("button")).find((b) => b.textContent === "重试")!;
    await act(async () => {
      retryBtn.click();
    });
    await settle();

    expect(host.querySelector('[data-task-agents-unstarted="task-draft-1"]')?.textContent).toContain("任务尚未启动");
  });

  it("surfaces partial live_workers/list errors alongside coordinator instead of silently hiding workers", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/live_workers/list")) {
        return Response.json(
          { status: "error", error: { code: "unavailable", message: "Worker pool timeout" } },
          { status: 503 },
        );
      }
      if (String(url).includes("/tasks/detail")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-partial-err",
            status: "running",
            coordinator_mode: "employee",
            manager_id: "manager",
            manager_name: "前台秘书",
            steps: [],
          },
        });
      }
      return Response.json({ status: "ok", result: { targets: [] } });
    }));

    await act(async () => {
      root.render(<TaskAgentsTree taskId="task-partial-err" expanded />);
    });
    await settle();

    expect(host.querySelector('[data-task-agent-kind="coordinator"]')?.textContent).toContain("前台秘书");
    expect(host.querySelector('[data-task-agents-workers-error="task-partial-err"]')?.textContent).toContain(
      "Worker pool timeout",
    );
  });

  it("stops event propagation when TaskAgentsToggleButton is clicked inside a clickable card", () => {
    const onCardClick = vi.fn();
    const onToggle = vi.fn();
    act(() => {
      root.render(
        <div onClick={onCardClick}>
          <TaskAgentsToggleButton taskId="t-stop" taskLabel="Card" expanded={false} onToggle={onToggle} showLabel />
        </div>,
      );
    });
    const btn = host.querySelector<HTMLButtonElement>('[data-task-agents-toggle="t-stop"]')!;
    act(() => {
      btn.click();
    });
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(onCardClick).not.toHaveBeenCalled();
  });

  it("switches WorkPage directly into a Live Worker session when clicking a #work/task/.../agent/live-... deep link", async () => {
    const worker = makeWorker({ dispatch_id: "dsp-99", seat_key: "lane_grok", task_id: "task-deep-1" });
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      const s = String(url);
      if (s.includes("/task_conversations/get")) {
        return Response.json({ status: "ok", result: { enabled: true, manager_answers: true } });
      }
      if (s.includes("/tasks/detail")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-deep-1",
            title: "Deep link task",
            name: "Deep link task",
            requirement: "Check worker",
            status: "running",
            group: "in_progress",
            coordinator_mode: "employee",
            manager_id: "manager",
            manager_name: "前台秘书",
            project_id: "proj-1",
            project_name: "Core",
            steps: [],
            gates: [],
          },
        });
      }
      if (s.includes("/tasks/activity")) {
        return Response.json({ status: "ok", result: { activity: [] } });
      }
      if (s.includes("/tasks/work_list")) {
        return Response.json({ status: "ok", result: { items: [], next_cursor: null } });
      }
      if (s.includes("/tasks/archived_list")) {
        return Response.json({ status: "ok", result: { items: [] } });
      }
      if (s.includes("/live_workers/list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "task-deep-1",
            coordinator_mode: "employee",
            coordinator_session_key: "task:web:task-deep-1",
            workers: [worker],
          },
        });
      }
      if (s.includes("/live_workers/read")) {
        return Response.json({
          status: "ok",
          result: {
            worker: { ...worker, spec: "Investigate" },
            events: [{ seq: 1, kind: "assistant", text: "Hello from lane_grok", created_at: "2026-12-21T00:01:00Z" }],
            room_messages: [],
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onNavigate = vi.fn();
    await act(async () => {
      root.render(
        <WorkPage
          sub="task/task-deep-1/agent/live-dsp-99"
          onNavigate={onNavigate}
        />,
      );
    });
    await settle(12);

    // Deep link normalizes to task/task-deep-1 while rendering the LiveWorkerPanel for lane_grok.
    expect(onNavigate).toHaveBeenCalledWith("task/task-deep-1");
    expect(host.querySelector('[data-live-worker-pill="lane_grok"]')?.getAttribute("aria-pressed")).toBe("true");
    expect(host.textContent).toContain("Hello from lane_grok");
  });
});
