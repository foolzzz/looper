// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConsensusStatusBadge } from "@/components/consensus-badge";
import { filterLegacyStepAgents, WorkPage } from "@/pages/work";
import type { ChatTargetInfo } from "@/lib/api";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

const EMPLOYEE_TASK_DETAIL = {
  task_id: "t-emp-clean",
  title: "[critical] service.counter · Region-A",
  name: "[critical] service.counter · Region-A",
  requirement: "Investigate alert latency spike",
  status: "running",
  group: "in_progress",
  phase: "executing",
  project_id: "p-ops",
  project_name: "ops",
  work_dir: "/repo/ops",
  coordinator_mode: "employee",
  manager_id: "manager-ops-leader",
  manager_name: "ops-leader",
  steps: [],
  gates: [],
  roles: [],
  agents: null,
  builtin_role_stats: { worker: { runs: 0, cost_usd: 0 }, reviewer: { runs: 0, cost_usd: 0 } },
  created_at: "2026-12-18T04:00:00Z",
  updated_at: "2026-12-18T04:05:00Z",
  completed_at: null,
  attempt_ended_at: null,
  config: {},
  origin_channel_id: "web",
  result_summary: null,
  error: null,
  fail_kind: null,
  task_budget_usd: null,
  own_budget_usd: null,
  goal_id: "g-emp-clean",
  planner_id: null,
  correlation_id: "c-emp-clean",
  schedule_id: null,
  schedule_name: null,
  continues_schedule_session: false,
};

const LIVE_WORKERS_LIST = {
  task_id: "t-emp-clean",
  coordinator_mode: "employee",
  coordinator_session_key: "task:web:t-emp-clean",
  review_enabled: false,
  global_review_enabled: false,
  task_review_override: null,
  consensus: {
    ready: false,
    agreed_seats: ["reviewer@review"],
    working_seats: ["lane_neon", "lane_grok"],
    open_concerns: [],
  },
  workers: [
    {
      dispatch_id: "lw-neon-001",
      task_id: "t-emp-clean",
      manager_id: "manager-ops-leader",
      seat_key: "lane_neon",
      role_key: "lane_neon",
      role_kind: "work",
      review_mode: null,
      review_verdict: null,
      state: "working",
      transport_mode: "acp_resident",
      can_steer: true,
      turn_count: 2,
      total_input_tokens: 1000,
      cached_input_tokens: 500,
      files_modified: [],
      owned_paths: [],
      created_at: "2026-12-18T04:01:00Z",
      updated_at: "2026-12-18T04:04:00Z",
      idle_expires_at: null,
    },
    {
      dispatch_id: "lw-grok-002",
      task_id: "t-emp-clean",
      manager_id: "manager-ops-leader",
      seat_key: "lane_grok",
      role_key: "lane_grok",
      role_kind: "work",
      review_mode: null,
      review_verdict: null,
      state: "working",
      transport_mode: "per_turn_fallback",
      can_steer: false,
      turn_count: 1,
      total_input_tokens: 500,
      cached_input_tokens: 0,
      files_modified: [],
      owned_paths: [],
      created_at: "2026-12-18T04:01:30Z",
      updated_at: "2026-12-18T04:04:10Z",
      idle_expires_at: null,
    },
    {
      dispatch_id: "lw-rev-003",
      task_id: "t-emp-clean",
      manager_id: "manager-ops-leader",
      seat_key: "reviewer@review",
      role_key: "reviewer",
      role_kind: "review",
      review_mode: "async",
      review_verdict: null,
      state: "idle",
      transport_mode: "acp_resident",
      can_steer: false,
      turn_count: 1,
      total_input_tokens: 400,
      cached_input_tokens: 100,
      files_modified: [],
      owned_paths: [],
      created_at: "2026-12-18T04:02:00Z",
      updated_at: "2026-12-18T04:04:20Z",
      idle_expires_at: null,
    },
  ],
};

function makeFetchMock() {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const body = typeof init?.body === "string" && init.body ? JSON.parse(init.body) : {};
    const ok = (result: unknown) =>
      new Response(JSON.stringify({ status: "ok", result }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });

    if (url.includes("/api/v1/tasks/work_list")) {
      return ok(body.section === "open"
        ? {
          items: [
            {
              task_id: EMPLOYEE_TASK_DETAIL.task_id,
              title: EMPLOYEE_TASK_DETAIL.title,
              project_id: EMPLOYEE_TASK_DETAIL.project_id,
              project_name: EMPLOYEE_TASK_DETAIL.project_name,
              status: EMPLOYEE_TASK_DETAIL.status,
              group: EMPLOYEE_TASK_DETAIL.group,
              last_activity_at: EMPLOYEE_TASK_DETAIL.updated_at,
              last_seq: 1,
              waiting_gates: 0,
              needs_you: false,
              unseen: false,
            },
          ],
          next_cursor: null,
        }
        : { items: [], schedules: [], next_cursor: null });
    }
    if (url.includes("/api/v1/tasks/mark_seen")) return ok({});
    if (url.includes("/api/v1/tasks/select")) return ok({ kind: "none", searched: {} });
    if (url.includes("/api/v1/tasks/detail")) return ok(EMPLOYEE_TASK_DETAIL);
    if (url.includes("/api/v1/live_workers/list")) return ok(LIVE_WORKERS_LIST);
    if (url.includes("/api/v1/live_workers/read")) {
      const worker = LIVE_WORKERS_LIST.workers.find((w) => w.dispatch_id === body.dispatch_id) ?? LIVE_WORKERS_LIST.workers[1];
      return ok({
        worker: {
          ...worker,
          spec: "Inspect metrics and logs",
          system_prompt: "System instructions",
          files_modified: [],
          owned_paths: [],
        },
        events: [],
        room_messages: [],
      });
    }
    if (url.includes("/api/v1/operator_chat/targets")) {
      return ok({
        targets: [
          { kind: "manager", id: "manager", name: "前台秘书", can_send: true },
          { kind: "planner", id: "planner-t-emp-clean", task_id: "t-emp-clean", can_send: false },
          { kind: "worker", id: "live-lw-neon-001", task_id: "t-emp-clean", can_send: false },
          { kind: "worker", id: "live-lw-grok-002", task_id: "t-emp-clean", can_send: false },
        ],
      });
    }
    if (url.includes("/api/v1/operator_chat/messages")) {
      return ok({ messages: [], has_more: false, next_before: null, turn_state: "idle" });
    }
    if (url.includes("/api/v1/operator_chat/sessions")) return ok({ sessions: [] });
    if (url.includes("/api/v1/managers/list")) {
      return ok({
        managers: [
          { id: "manager", name: "前台秘书", enabled: true },
          { id: "manager-ops-leader", name: "ops-leader", enabled: true },
        ],
      });
    }
    if (url.includes("/api/v1/project_admin/list")) {
      return ok({ projects: [{ project_id: "p-ops", name: "ops", work_dir: "/repo/ops" }], projects_root: "" });
    }
    if (url.includes("/api/v1/tasks/list")) return ok({ tasks: [], total: 0 });
    if (url.includes("/api/v1/runs/tree")) {
      return ok({
        task_id: EMPLOYEE_TASK_DETAIL.task_id,
        nodes: [
          {
            id: 42,
            kind: "worker",
            status: "running",
            state: "asking",
            agent_id: "live-lw-grok-002",
            seat: "lane_grok",
            parent_record_id: null,
            started_at: "2026-12-18T04:01:30Z",
            ended_at: null,
            wait_intervals: [],
            spawner: { seat: "ops-leader", role: "coordinator" },
            reason: "live_worker_dispatch",
            model: "grok-4.7",
            own_cost: { subscription_usd: 0, api_usd: 0 },
            subtree_cost: { subscription_usd: 0, api_usd: 0 },
          },
        ],
      });
    }
    if (url.includes("/api/v1/task_conversations/get")) return ok({ enabled: false });
    if (url.includes("/api/v1/chat_settings/get")) return ok({ task_conversations_enabled: false });
    if (url.includes("/api/v1/attention/")) return ok({ total: 0, sections: [], enabled: false });
    if (url.includes("/api/v1/system/status")) return ok({ status: "running", checks: [] });
    if (url.includes("/api/v1/tasks/activity")) return ok({ activity: [] });
    return ok({});
  });
}

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 15));
    });
  }
}

describe("filterLegacyStepAgents", () => {
  const sampleTargets: ChatTargetInfo[] = [
    { kind: "planner", id: "planner-t1", task_id: "t1", can_send: false },
    { kind: "worker", id: "live-lw-111", task_id: "t1", can_send: false },
    { kind: "worker", id: "worker-abc", task_id: "t1", can_send: false },
    { kind: "reviewer", id: "reviewer-def", task_id: "t1", can_send: false },
  ];

  it("hides all legacy step tabs for employee-mode tasks with no historical steps", () => {
    expect(filterLegacyStepAgents(sampleTargets, true, false)).toEqual([]);
  });

  it("always excludes live-lw-* rows while preserving genuine legacy worker/reviewer targets", () => {
    expect(filterLegacyStepAgents(sampleTargets, false, true).map((t) => t.id)).toEqual([
      "worker-abc",
      "reviewer-def",
    ]);
    expect(filterLegacyStepAgents(sampleTargets, true, true).map((t) => t.id)).toEqual([
      "worker-abc",
      "reviewer-def",
    ]);
  });
});

describe("Work employee header cleanup", () => {
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    window.localStorage.clear();
    vi.stubGlobal("fetch", makeFetchMock());
    vi.stubGlobal("EventSource", class {
      addEventListener() {}
      removeEventListener() {}
      close() {}
    });
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    host.remove();
    vi.unstubAllGlobals();
  });

  it("renders actual coordinator name pill, merges per-seat consensus indicators, hides dead legacy tabs, and deduplicates badges", async () => {
    window.history.replaceState(null, "", "#work/task/t-emp-clean");
    const onNavigate = vi.fn();
    await act(async () => {
      root.render(<WorkPage sub="task/t-emp-clean" onNavigate={onNavigate} />);
    });
    await settle();

    const strip = host.querySelector("[data-live-workers-strip]")!;
    expect(strip).not.toBeNull();

    // Coordinator pill displays the actual Digital Employee name instead of generic "数字员工会话".
    const coordPill = strip.querySelector<HTMLButtonElement>("[data-live-worker-coordinator-pill]")!;
    expect(coordPill).not.toBeNull();
    expect(coordPill.textContent).toContain("ops-leader");
    expect(coordPill.getAttribute("aria-pressed")).toBe("true");
    expect(host.textContent).not.toContain("数字员工会话");
    expect(host.querySelector('[aria-label="任务智能体会话"]')).toBeNull();

    // Inline working-seat consensus dropdown ("2 席位执行中") is suppressed beside seat pills; agreed icon sits on reviewer seat pill.
    expect(strip.querySelector("[data-consensus-badge]")).toBeNull();
    const reviewerPill = strip.querySelector('[data-live-worker-pill="reviewer@review"]')!;
    expect(reviewerPill.querySelector("[data-seat-consensus-agreed]")).not.toBeNull();

    // Clicking lane_grok opens LiveWorkerPanel with 1 back button and no duplicate role_key badge or duplicate consensus badge.
    const grokPill = strip.querySelector<HTMLButtonElement>('[data-live-worker-pill="lane_grok"]')!;
    await act(async () => {
      grokPill.click();
    });
    await settle();

    const panel = host.querySelector('[data-live-worker-panel="lw-grok-002"]')!;
    expect(panel).not.toBeNull();
    expect(host.querySelectorAll("[data-live-worker-back-thread]")).toHaveLength(1);
    expect(panel.querySelector("[data-consensus-badge]")).toBeNull();
    // Seat badge appears once; duplicate role_key outline badge is suppressed when role_key === seat_key.
    const headerBadges = Array.from(panel.querySelectorAll("span")).filter(
      (el) => el.children.length === 0 && el.textContent === "lane_grok",
    );
    expect(headerBadges).toHaveLength(1);
  });

  it("redirects #work/task/<id>/agent/live-lw-<dispatch_id> deep links into LiveWorkerPanel", async () => {
    window.history.replaceState(null, "", "#work/task/t-emp-clean/agent/live-lw-grok-002");
    const onNavigate = vi.fn();
    await act(async () => {
      root.render(<WorkPage sub="task/t-emp-clean/agent/live-lw-grok-002" onNavigate={onNavigate} />);
    });
    await settle();

    expect(onNavigate).toHaveBeenCalledWith("task/t-emp-clean");
    expect(host.querySelector('[data-live-worker-panel="lw-grok-002"]')).not.toBeNull();
  });

  it("renders RunTree in-place when clicking the Trace tab and links live-lw nodes back to seat chat", async () => {
    window.history.replaceState(null, "", "#work/task/t-emp-clean");
    await act(async () => {
      root.render(<WorkPage sub="task/t-emp-clean" onNavigate={vi.fn()} />);
    });
    await settle();

    const traceTab = host.querySelector<HTMLButtonElement>('[data-work-tab="trace"]')!;
    expect(traceTab).not.toBeNull();
    await act(async () => {
      traceTab.click();
    });
    await settle();

    expect(host.querySelector("[data-work-trace-panel]")).not.toBeNull();
    const seatLink = host.querySelector<HTMLAnchorElement>('[data-run-seat-chat-link="42"]')!;
    expect(seatLink).not.toBeNull();
    expect(seatLink.getAttribute("href")).toBe("#work/task/t-emp-clean/agent/live-lw-grok-002");
  });

  it("renders overlay open-concerns popover in ConsensusStatusBadge when inlineWithSeats is true", async () => {
    await act(async () => {
      root.render(
        <ConsensusStatusBadge
          inlineWithSeats
          consensus={{
            ready: false,
            agreed_seats: ["reviewer@review"],
            working_seats: ["lane_grok"],
            open_concerns: [
              {
                thread_id: 7,
                message_id: 19,
                from: "reviewer@review",
                to: ["lane_grok"],
                body_preview: "Please confirm retry cap",
              },
            ],
          }}
        />,
      );
    });

    const toggle = host.querySelector<HTMLButtonElement>("[data-consensus-toggle]")!;
    expect(toggle.textContent).toContain("1 项待澄清质疑");
    await act(async () => {
      toggle.click();
    });
    const details = host.querySelector("[data-consensus-details]")!;
    expect(details.className).toContain("absolute");
    expect(details.textContent).toContain("Please confirm retry cap");
    expect(details.textContent).not.toContain("运行中席位");
    expect(details.textContent).not.toContain("已达成一致席位");
  });
});
