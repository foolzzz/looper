// @vitest-environment happy-dom
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function taskDetail(status: string) {
  return {
    task_id: "task-stopped-1",
    name: "Stopped job",
    title: "Stopped job",
    requirement: "Investigate timeout.",
    goal_id: "",
    status,
    group: status === "stopped" ? "attention" : "in_progress",
    phase: status,
    planner_id: null,
    correlation_id: "",
    created_at: "2026-12-15T08:00:00Z",
    updated_at: "2026-12-15T08:01:00Z",
    completed_at: null,
    attempt_ended_at: "2026-12-15T08:01:00Z",
    project_id: "p1",
    project_name: "Alpha",
    work_dir: "/w",
    cost: null,
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
    config: {},
    origin_channel_id: "",
    result_summary: null,
    error: null,
    fail_kind: null,
    task_budget_usd: null,
    own_budget_usd: null,
    steps: [],
    journal: [],
    progress: [],
    gates: [],
    roles: [],
    builtin_role_stats: null,
    agents: null,
    requirement_versions: [],
    supplements: [],
    manager_actions: [],
    profile_overrides: {},
  };
}

describe("TaskDetailRoute archive controls", () => {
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

  const settle = async () => {
    for (let i = 0; i < 6; i++) await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
  };

  it("archives and unarchives a stopped task while keeping Start and Start over available", async () => {
    const calls: { url: string; body: unknown }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ url, body });
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: taskDetail("stopped") });
      if (url === "/api/v1/tasks/archived_list") return Response.json({ status: "ok", result: { items: [], count: 0 } });
      if (url === "/api/v1/tasks/archive") {
        return Response.json({
          status: "ok",
          result: { task_id: "task-stopped-1", status: "stopped", archived: true, archived_at: "2026-12-15T09:00:00Z" },
        });
      }
      if (url === "/api/v1/tasks/unarchive") {
        return Response.json({
          status: "ok",
          result: { task_id: "task-stopped-1", status: "stopped", archived: false },
        });
      }
      if (url === "/api/v1/tasks/activity") return Response.json({ status: "ok", result: { activity: [] } });
      if (url === "/api/v1/tasks/conversation") return Response.json({ status: "ok", result: { rows: [], has_more: false } });
      return Response.json({});
    }));

    await act(async () => root.render(<TaskDetailRoute taskId="task-stopped-1" onBack={() => {}} />));
    await settle();

    const button = (label: string) =>
      [...container.querySelectorAll<HTMLButtonElement>("button")].find(
        (b) => (b.getAttribute("aria-label") ?? b.textContent?.trim()) === label,
      );

    expect(button("Start")).toBeDefined();
    expect(button("Start over")).toBeDefined();
    const archiveBtn = button("归档");
    expect(archiveBtn).toBeDefined();
    expect(container.textContent).not.toContain("已归档");

    await act(async () => archiveBtn!.click());
    await settle();

    expect(calls.some((c) => c.url === "/api/v1/tasks/archive" && (c.body as { task_id: string }).task_id === "task-stopped-1")).toBe(true);
    expect(container.textContent).toContain("已归档");
    const unarchiveBtn = button("恢复归档");
    expect(unarchiveBtn).toBeDefined();

    await act(async () => unarchiveBtn!.click());
    await settle();

    expect(calls.some((c) => c.url === "/api/v1/tasks/unarchive" && (c.body as { task_id: string }).task_id === "task-stopped-1")).toBe(true);
    expect(container.textContent).not.toContain("已归档");
    expect(button("归档")).toBeDefined();
  });

  it("shows the archived badge immediately when archived_list includes the stopped task", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: taskDetail("stopped") });
      if (url === "/api/v1/tasks/archived_list") {
        return Response.json({
          status: "ok",
          result: {
            items: [{
              task_id: "task-stopped-1",
              title: "Stopped job",
              project_id: "p1",
              project_name: "Alpha",
              status: "stopped",
              archived_at: "2026-12-15T09:00:00Z",
            }],
            count: 1,
          },
        });
      }
      return Response.json({});
    }));

    await act(async () => root.render(<TaskDetailRoute taskId="task-stopped-1" onBack={() => {}} />));
    await settle();

    expect(container.textContent).toContain("已归档");
    const unarchiveBtn = [...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-label") === "恢复归档");
    expect(unarchiveBtn).toBeDefined();
  });

  it("does not show archive action or probe archived_list for a running task", async () => {
    const urls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      urls.push(url);
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: taskDetail("running") });
      return Response.json({});
    }));

    await act(async () => root.render(<TaskDetailRoute taskId="task-stopped-1" onBack={() => {}} />));
    await settle();

    expect(urls).not.toContain("/api/v1/tasks/archived_list");
    expect([...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-label") === "归档")).toBeUndefined();
  });
});
