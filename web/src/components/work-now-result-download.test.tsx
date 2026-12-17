// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WorkNow } from "@/components/work-now";
import type { TaskDetail, UserGate } from "@/lib/api";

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

  it("collapses resolved gates into a single-line pill by default and expands on click", () => {
    const closedGate = (step: string, closedAt: string): UserGate => ({
      step,
      step_id: `step-${step}`,
      state: "passed",
      topic: `Resolved gate ${step}`,
      findings: "",
      summary: { decisions: [`Decision for ${step}`], assumptions: [], open: [] },
      resolution: "",
      agenda: [],
      ended_by_user: false,
      plan_change: null,
      depends_on: [],
      waiting_on: null,
      not_delivered: 0,
      retry_at: null,
      turns: 1,
      reminders: 0,
      opened_at: "2026-12-12T00:00:00Z",
      first_reply_at: "2026-12-12T00:01:00Z",
      closed_at: closedAt,
      channel_posts: null,
    });
    const task = completedTask({
      status: "running",
      phase: "executing",
      gates: [
        closedGate("g1", "2026-12-12T00:02:00Z"),
        closedGate("g2", "2026-12-12T00:03:00Z"),
        closedGate("g3", "2026-12-12T00:04:00Z"),
      ],
    });

    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    act(() => {
      root!.render(<WorkNow task={task} messages={[]} onGateChanged={vi.fn()} />);
    });

    const toggle = host.querySelector<HTMLButtonElement>("[data-now-resolved-gates]");
    expect(toggle).not.toBeNull();
    expect(toggle?.textContent).toContain("已处理 3 个关卡");
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(host.textContent).not.toContain("需要你做什么");

    const wrap = host.querySelector<HTMLElement>("[data-now-gates-wrap]");
    expect(wrap?.className).toContain("hidden");
    const details = [...host.querySelectorAll<HTMLDetailsElement>("details[id^='gate-']")];
    expect(details).toHaveLength(3);
    expect(details.every((el) => !el.open)).toBe(true);

    act(() => {
      toggle!.click();
    });
    expect(toggle?.getAttribute("aria-expanded")).toBe("true");
    expect(wrap?.className).not.toContain("hidden");
    expect(host.textContent).toContain("已处理关卡（3）");
  });

  it("keeps waiting gates immediately visible without hiding behind resolved toggle", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: { messages: [] } })));
    const waitingGate: UserGate = {
      step: "confirm",
      step_id: "step-confirm",
      state: "open",
      topic: "Approve deployment?",
      findings: "Ready to ship",
      summary: null,
      resolution: "",
      agenda: [{ id: "q1", question: "Proceed now?", options: ["Yes", "No"], status: "open", answer: "" }],
      ended_by_user: false,
      plan_change: null,
      depends_on: [],
      waiting_on: "user",
      not_delivered: 0,
      retry_at: null,
      turns: 0,
      reminders: 0,
      opened_at: "2026-12-12T00:05:00Z",
      first_reply_at: null,
      closed_at: null,
      channel_posts: null,
    };
    const task = completedTask({
      status: "waiting_user",
      phase: "waiting_user",
      gates: [waitingGate],
    });

    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => {
      root!.render(<WorkNow task={task} messages={[]} onGateChanged={vi.fn()} />);
    });

    expect(host.querySelector("[data-now-resolved-gates]")).toBeNull();
    expect(host.textContent).toContain("需要你做什么");
    expect(host.textContent).toContain("Approve deployment?");
    const wrap = host.querySelector<HTMLElement>("[data-now-gates-wrap]");
    expect(wrap?.className).not.toContain("hidden");
    vi.unstubAllGlobals();
  });
});
