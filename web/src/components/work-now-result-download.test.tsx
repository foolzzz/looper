// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WorkNow } from "@/components/work-now";
import type { TaskDetail } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement | null = null;
let root: ReturnType<typeof createRoot> | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  host?.remove();
  root = null;
  host = null;
  vi.restoreAllMocks();
});

function completedTask(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    task_id: "task-work1",
    goal_id: "goal-1",
    project_id: "proj-1",
    project_name: "Demo",
    name: "Full Audit",
    title: "Full Audit",
    requirement: "Audit everything",
    status: "completed",
    phase: "completed",
    work_dir: "/tmp/demo",
    config: {},
    origin_channel_id: "channel-lark_bot",
    result_summary: "# Audit\n\n" + "Detailed finding.\n".repeat(120),
    error: null,
    fail_kind: null,
    task_budget_usd: null,
    own_budget_usd: null,
    created_at: "2026-12-12T00:00:00Z",
    updated_at: "2026-12-12T00:05:00Z",
    completed_at: "2026-12-12T00:05:00Z",
    attempt_ended_at: "2026-12-12T00:05:00Z",
    steps: [],
    delivery: {
      state: "not_applicable",
      parts_sent: 0,
      parts_total: 0,
      chars_sent: 0,
      chars_total: 2400,
      in_progress: false,
      budget_seconds: null,
      wind_down_seconds: null,
      remaining_seconds: null,
      budget_exhausted: false,
      failed_message: null,
      file_delivery_status: "permission_missing",
      file_delivery: {
        status: "permission_missing",
        filename: "task-work1-Full-Audit.md",
        byte_size: 2400,
        channel_id: "channel-lark_bot",
        operator_note: "注：完整结果文件（task-work1-Full-Audit.md）未发送 — 机器人缺少 im:resource 权限。",
      },
    },
    ...overrides,
  } as TaskDetail;
}

describe("WorkNow result file download", () => {
  it("shows download button and degradation note for completed task and triggers .md download", () => {
    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:work-result");
    const revokeUrl = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    act(() => {
      root!.render(<WorkNow task={completedTask()} messages={[]} />);
    });

    const expand = [...host.querySelectorAll("button")].find((btn) => btn.textContent?.includes("展开"));
    expect(expand).toBeTruthy();
    act(() => expand!.click());

    const notice = host.querySelector("[data-now-file-notice]");
    expect(notice?.textContent).toContain("im:resource");

    const downloadBtn = [...host.querySelectorAll("button")].find((btn) =>
      btn.textContent?.includes("下载完整结果 (.md)"),
    );
    expect(downloadBtn).toBeTruthy();
    act(() => downloadBtn!.click());

    expect(createUrl).toHaveBeenCalledTimes(1);
    expect(click).toHaveBeenCalledTimes(1);
    expect(revokeUrl).toHaveBeenCalledWith("blob:work-result");
  });
});
