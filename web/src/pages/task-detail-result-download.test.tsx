// @vitest-environment happy-dom
import { act } from "react";
import { type Root, createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskDetailRoute } from "@/pages/task-detail";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function completedDetail() {
  return {
    task_id: "task-dl1",
    name: "Quarterly Audit",
    title: "Quarterly Audit",
    requirement: "Write full audit report.",
    goal_id: "",
    status: "completed",
    group: "done",
    phase: "completed",
    planner_id: null,
    correlation_id: "",
    created_at: "2026-12-12T08:00:00Z",
    updated_at: "2026-12-12T08:05:00Z",
    completed_at: "2026-12-12T08:05:00Z",
    attempt_ended_at: "2026-12-12T08:05:00Z",
    project_id: "p1",
    project_name: "P",
    work_dir: "/w",
    cost: null,
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
    config: {},
    origin_channel_id: "channel-lark_bot",
    result_summary: "# Audit Report\n\n" + "Full detail line.\n".repeat(100),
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
    delivery: {
      state: "not_applicable",
      parts_sent: 0,
      parts_total: 0,
      chars_sent: 0,
      chars_total: 1900,
      in_progress: false,
      budget_seconds: null,
      wind_down_seconds: null,
      remaining_seconds: null,
      budget_exhausted: false,
      failed_message: null,
      file_delivery_status: "permission_missing",
      file_delivery: {
        status: "permission_missing",
        filename: "task-dl1-Quarterly-Audit.md",
        byte_size: 1900,
        channel_id: "channel-lark_bot",
        operator_note: "注：完整结果文件（task-dl1-Quarterly-Audit.md）未发送 — 机器人缺少 im:resource 权限。",
      },
    },
  };
}

describe("TaskDetail result file download", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/tasks/detail") return Response.json({ status: "ok", result: completedDetail() });
      if (url === "/api/v1/tasks/activity") return Response.json({ status: "ok", result: { activity: [] } });
      if (url === "/api/v1/tasks/conversation") return Response.json({ status: "ok", result: { rows: [], has_more: false } });
      if (url === "/api/v1/runs/for_task") return Response.json({ status: "ok", result: { runs: [] } });
      if (url === "/api/v1/metrics/step_attempts") {
        return new Response("{}", { status: 404 });
      }
      if (url === "/api/v1/task_feedback/get") return Response.json({ status: "ok", result: { feedback: null } });
      if (url === "/api/v1/knowledge_drafts/list") return Response.json({ status: "ok", result: { drafts: [] } });
      return Response.json({ status: "ok", result: {} });
    }));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("renders download button and degradation banner in Final summary and downloads verbatim .md", async () => {
    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:detail-md");
    const revokeUrl = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    await act(async () => {
      root.render(<TaskDetailRoute taskId="task-dl1" onBack={() => {}} />);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    const notice = container.querySelector('[data-testid="file-delivery-degradation"]');
    expect(notice?.textContent).toContain("im:resource");

    const downloadBtn = [...container.querySelectorAll("button")].find((btn) =>
      btn.textContent?.includes("下载完整结果 (.md)"),
    );
    expect(downloadBtn).toBeTruthy();

    act(() => downloadBtn!.click());
    expect(createUrl).toHaveBeenCalledTimes(1);
    expect(click).toHaveBeenCalledTimes(1);
    expect(revokeUrl).toHaveBeenCalledWith("blob:detail-md");
  });
});
