// @vitest-environment happy-dom
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// Two failed tasks (a page that stops polling), each with a requirement the Overview alone shows.
const REQUIREMENTS: Record<string, string> = { "task-a": "Build the A parser.", "task-b": "Write the B docs." };

function detail(id: string) {
  return {
    task_id: id, name: id, requirement: REQUIREMENTS[id], goal_id: "", status: "failed", group: "attention",
    phase: "failed", planner_id: null, correlation_id: "", created_at: "2026-10-17T08:00:00Z",
    updated_at: "2026-10-17T08:01:00Z", completed_at: "2026-10-17T08:01:00Z", project_id: "p1", project_name: "P",
    work_dir: "/w", cost: null, schedule_id: null, schedule_name: null, continues_schedule_session: false, config: {}, origin_channel_id: "",
    result_summary: null, error: "it failed", fail_kind: null, task_budget_usd: null, own_budget_usd: null,
    steps: [], journal: [], progress: [], gates: [], roles: [], builtin_role_stats: null, agents: null,
    requirement_versions: [], supplements: [], manager_actions: [], profile_overrides: {},
  };
}


const TEMPLATE = {
  key: "pr", name: "PR review", updated_at: "2026-10-01T00:00:00Z",
  inputs: [{ key: "url", label: "Link", value: "https://github.com/o/r/pull/7" }],
  planner_instructions: "Read the diff.",
};

describe("TaskDetailRoute manager attribution", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const show = async (extra: Record<string, unknown>) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: { ...detail("task-a"), ...extra } });
      if (url === "/api/v1/tasks/activity") return Response.json({ status: "ok", result: { activity: [] } });
      if (url === "/api/v1/tasks/conversation") return Response.json({ status: "ok", result: { rows: [], has_more: false } });
      return Response.json({});
    }));
    await act(async () => root.render(<TaskDetailRoute taskId="task-a" onBack={() => {}} />));
    for (let i = 0; i < 5; i++) await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
  };

  it("names the Manager and template and links the inputs", async () => {
    await show({ manager_id: "manager-review", manager_name: "Code review", template: TEMPLATE });
    expect(container.textContent).toContain("Created by Code review · template PR review");
    const link = container.querySelector('a[href="https://github.com/o/r/pull/7"]');
    expect(link?.getAttribute("rel")).toBe("noopener noreferrer");
    expect(container.textContent).toContain("Read the diff.");
  });

  it("shows nothing new for a default Manager's task without a template", async () => {
    await show({ manager_id: "manager", manager_name: "Manager", template: null });
    expect(container.textContent).not.toContain("Created by");
    expect(container.querySelector('[aria-labelledby="task-process-record-title"]')).toBeNull();
  });

  it("shows the full structured process record independently of the result", async () => {
    const longReview = "- review_a: " + "Verified boundary evidence. ".repeat(60) + "Complete review tail.";
    await show({ process_record: {
      sections: { Escalations: ["- Continue? pending"], Verification: ["- HEAD abc123: failed"],
        Reviews: [longReview], Roles: ["- dev: example-runtime"] },
      remote_safety: "Remote-environment safety (read-only / dry run) is not enforced by Looper",
      omitted: 3,
    } });
    const record = container.querySelector('[aria-labelledby="task-process-record-title"]');
    expect(record?.textContent).toContain(longReview);
    expect(record?.textContent).toContain("HEAD abc123: failed");
    expect(record?.textContent).toContain("Continue? pending");
    expect(record?.textContent).toContain("is not enforced by Looper");
    expect(record?.textContent).toContain("3 records omitted.");
    expect(Array.from(record?.querySelectorAll("h4") ?? []).map((h) => h.textContent))
      .toEqual(["Roles", "Reviews", "Verification", "Escalations"]);
  });

  it("shows grouped runs separately from the role assignments", async () => {
    await show({ process_record: {
      sections: { Roles: ["- dev: cursor-agent / actual-model"], Reviews: [], Verification: [], Escalations: [],
        Runs: ["- 12 worker runs on actual-model", "- worker: fallback from first-profile"] },
      remote_safety: "Remote-environment safety (read-only / dry run) is not enforced by Looper",
      omitted: 0,
    } });
    const record = container.querySelector('[aria-labelledby="task-process-record-title"]');
    expect(record?.textContent).toContain("dev: cursor-agent / actual-model");
    expect(record?.textContent).toContain("12 worker runs on actual-model");
    expect(record?.textContent).toContain("worker: fallback from first-profile");
    expect(Array.from(record?.querySelectorAll("h4") ?? []).map((h) => h.textContent))
      .toEqual(["Roles", "Reviews", "Verification", "Escalations", "Runs"]);
  });

  it("hides an empty runs section", async () => {
    await show({ process_record: {
      sections: { Roles: [], Reviews: [], Verification: [], Escalations: [], Runs: [] },
      remote_safety: "Remote-environment safety (read-only / dry run) is not enforced by Looper", omitted: 0,
    } });
    const record = container.querySelector('[aria-labelledby="task-process-record-title"]');
    expect(Array.from(record?.querySelectorAll("h4") ?? []).map((h) => h.textContent))
      .toEqual(["Roles", "Reviews", "Verification", "Escalations"]);
  });

  const action = (extra: Record<string, unknown>) => ({
    manager_id: "manager", created_at: "2026-10-17T08:00:00Z", channel: "web", tool: "looper_task_control",
    arguments: { task_id: "task-a", action: "stop" }, risk: "write", status: "ok", confirmation_id: null, ...extra,
  });

  it("names the client of an action that came through loopercli", async () => {
    await show({ manager_actions: [action({ channel: "api", client_name: "laptop" })] });
    expect(container.textContent).toContain("loopercli · laptop");
    expect(container.textContent).not.toMatch(/\bapi ·/);
  });

  it("names the client when the Manager acted in a client's conversation", async () => {
    await show({ manager_actions: [action({ channel: "web", client_name: "laptop" })] });
    expect(container.textContent).toContain("loopercli · laptop");
  });

  it("shows the channel of an action without a client", async () => {
    await show({ manager_actions: [action({ channel: "telegram", client_name: null })] });
    expect(container.textContent).toContain("telegram ·");
    expect(container.textContent).not.toContain("loopercli");
  });

  it("shows employee coordination status instead of legacy Pending in Overview Phase card", async () => {
    await show({
      status: "executing",
      group: "in_progress",
      phase: "coordinating",
      coordinator_mode: "employee",
      completed_at: null,
      error: null,
    });
    expect(container.textContent).not.toContain("Pending");
    expect(container.textContent).toMatch(/协调中|Coordinating|等待数字员工响应|Waking coordinator/);
  });
});
