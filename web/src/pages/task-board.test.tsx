// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskBoardPage } from "@/pages/task-board";
import { fetchTaskBoard, mapTaskStatusToBoardColumn } from "@/lib/api-dashboard";
import { answerWorkItem } from "@/lib/api-work-items";
import { resetTaskBoardState, saveTaskBoardState } from "@/lib/task-board-state";
import { V1Error } from "@/lib/v1";
import { fetchTasks } from "@/lib/api";
import dashboardContractSamples from "../../../tests/fixtures/dashboard_contract_samples.json";

vi.mock("@/lib/api-dashboard", async (original) => ({
  ...(await original<typeof import("@/lib/api-dashboard")>()),
  fetchTaskBoard: vi.fn(),
}));
vi.mock("@/lib/api-work-items", async (original) => ({
  ...(await original<typeof import("@/lib/api-work-items")>()),
  answerWorkItem: vi.fn(),
}));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchTasks: vi.fn(),
}));
vi.mock("@/lib/polling", () => ({
  startRealtimeTopic: vi.fn(() => () => {}),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("TaskBoardPage", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    resetTaskBoardState();
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);

    vi.mocked(fetchTaskBoard).mockResolvedValue({
      columns: { planned: 0, in_progress: 1, needs_you: 1, waiting: 0, done: 1 },
      items: [
        {
          task_id: "t-needs",
          title: "Approve migration rollout",
          status: "waiting_user",
          board_column: "needs_you",
          project_tag: "Core",
          bot_tag: "LeadBot",
          active_workers: [{ dispatch_id: "d1", seat_key: "w1", state: "working", tool_name: "rg_search" }],
          active_worker_count: 1,
          pr_status: { number: 42, label: "PR #42", ci_state: "success", url: "https://example.com/pr/42" },
          diff_changed_files: 4,
          needs_you: {
            item_id: "wi-1",
            version: 2,
            title: "Proceed with staging deploy?",
            ask_id: "ask-1",
            recommended_key: "yes",
            options: [
              { key: "yes", label: "Approve", recommended: true },
              { key: "no", label: "Hold" },
            ],
          },
          elapsed_seconds: 125,
          cost_usd: 0.42,
        },
        {
          task_id: "t-run",
          title: "Implement trace waterfall",
          status: "running",
          board_column: "in_progress",
          project_tag: "Web",
          bot_tag: "DevBot",
          active_workers: [{ dispatch_id: "d2", seat_key: "w2", state: "working", tool_name: "edit_file" }],
          active_worker_count: 2,
          diff_changed_files: 7,
          elapsed_seconds: 420,
          cost_usd: 1.15,
        },
      ],
    });
    vi.mocked(answerWorkItem).mockResolvedValue({ item: {} as never, event: {} as never, woke: true });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("renders 5-column board, toggles to list, supports 1-click Needs You, badge jumps, and J/K/Enter", async () => {
    const onOpenTask = vi.fn();
    await act(async () => {
      root.render(<TaskBoardPage onOpenTask={onOpenTask} />);
    });

    // 5 columns rendered
    expect(container.querySelectorAll("[data-board-column-section]").length).toBe(5);
    expect(container.textContent).toContain("Approve migration rollout");
    expect(container.textContent).toContain("rg_search");

    // Clicking diff badge jumps straight to diff pane
    const diffBadge = container.querySelector<HTMLButtonElement>('[data-card-diff-badge="t-needs"]')!;
    await act(async () => {
      diffBadge.click();
    });
    expect(onOpenTask).toHaveBeenCalledWith("t-needs", { pane: "diff" });

    // Inline 1-click Needs You decision
    const approveBtn = container.querySelector<HTMLButtonElement>('[data-quick-decision="t-needs:yes"]')!;
    await act(async () => {
      approveBtn.click();
    });
    expect(answerWorkItem).toHaveBeenCalledWith(
      "wi-1",
      [{ ask_id: "ask-1", selected: ["yes"] }],
      { expected_version: 2, via: "dashboard" },
    );

    // Keyboard L switches to list view, J moves focus, Enter opens task
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "l" }));
    });
    expect(container.querySelector('[data-list-groups=""]')).not.toBeNull();

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "j" }));
    });
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter" }));
    });
    expect(onOpenTask).toHaveBeenCalledWith("t-needs");
  });

  it("falls back to legacy fetchTasks when /api/v1/dashboard/task_board returns 404", async () => {
    vi.mocked(fetchTaskBoard).mockRejectedValueOnce(new V1Error(404, "not_found", "Not found"));
    vi.mocked(fetchTasks).mockResolvedValueOnce({
      tasks: [
        {
          task_id: "legacy-1",
          name: "Legacy Task",
          requirement: "Legacy",
          goal_id: "",
          status: "running",
          group: "in_progress",
          phase: "running",
          planner_id: null,
          correlation_id: "",
          created_at: new Date().toISOString(),
          completed_at: null,
          project_id: "p1",
          project_name: "Demo",
          work_dir: "",
          schedule_id: null,
          schedule_name: null,
          continues_schedule_session: false,
        },
      ],
      next_before: null,
      counts: {},
      hidden_scheduled: 0,
    });

    await act(async () => {
      root.render(<TaskBoardPage onOpenTask={vi.fn()} />);
    });

    expect(container.textContent).toContain("Legacy Task");
  });

  it("renders raw Needs You payloads without top-level options and supports user_gate cards safely", async () => {
    vi.mocked(fetchTaskBoard).mockResolvedValueOnce({
      columns: { planned: 0, in_progress: 0, needs_you: 2, waiting: 0, done: 0 },
      items: [
        {
          card_id: "task:t-wi-raw",
          task_id: "t-wi-raw",
          work_item_id: "wi-raw",
          title: "Work item without top-level options",
          status: "running",
          board_column: "needs_you",
          active_workers: [],
          active_worker_count: 0,
          diff_changed_files: 0,
          needs_you: {
            item_id: "wi-raw",
            source: "work_item",
            question: "Ship to staging?",
            asks: [
              {
                id: "ask-raw",
                question: "Ship to staging?",
                options: [{ key: "ship", label: "Ship it" }],
                recommended_index: 0,
              },
            ],
            recommended_index: 0,
          } as never,
          elapsed_seconds: 30,
          cost_usd: 0.1,
        },
        {
          card_id: "task:t-gate-raw",
          task_id: "t-gate-raw",
          title: "Open user gate task",
          status: "waiting_user",
          board_column: "needs_you",
          active_workers: [],
          active_worker_count: 0,
          diff_changed_files: 0,
          needs_you: {
            item_id: null,
            source: "user_gate",
            question: "Approve design tradeoff",
            asks: [],
            recommended_index: null,
          } as never,
          elapsed_seconds: 45,
          cost_usd: 0.2,
        },
      ],
    });

    await act(async () => {
      root.render(<TaskBoardPage onOpenTask={vi.fn()} />);
    });

    expect(container.textContent).toContain("Work item without top-level options");
    expect(container.textContent).toContain("Open user gate task");
    expect(container.textContent).toContain("Approve design tradeoff");
  });

  it("handles standalone work items with null task_id during search and click navigation", async () => {
    const onOpenTask = vi.fn();
    const onOpenWorkItem = vi.fn();
    vi.mocked(fetchTaskBoard).mockResolvedValue({
      columns: { planned: 1, in_progress: 0, needs_you: 0, waiting: 0, done: 0 },
      items: [
        {
          card_id: "work_item:wi-standalone",
          task_id: null,
          work_item_id: "wi-standalone",
          title: "Plan roadmap",
          summary: "sample standalone work item",
          status: "planned",
          board_column: "planned",
          active_workers: [],
          active_worker_count: 0,
          diff_changed_files: 0,
          elapsed_seconds: 10,
          cost_usd: 0,
        },
      ],
    });

    await act(async () => {
      root.render(<TaskBoardPage onOpenTask={onOpenTask} onOpenWorkItem={onOpenWorkItem} />);
    });

    const searchInput = container.querySelector<HTMLInputElement>('[data-board-search=""]')!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
      setter?.call(searchInput, "sample");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const card = container.querySelector<HTMLElement>('[data-task-board-card="wi-standalone"]')!;
    expect(card).not.toBeNull();

    await act(async () => {
      card.click();
    });

    expect(onOpenTask).not.toHaveBeenCalled();
    expect(onOpenWorkItem).toHaveBeenCalledWith("wi-standalone");
  });

  it("maps active lifecycle statuses to in_progress, restores scroll after items load, and shows open comment counts distinctly", async () => {
    expect(mapTaskStatusToBoardColumn("planning")).toBe("in_progress");
    expect(mapTaskStatusToBoardColumn("verifying")).toBe("in_progress");
    expect(mapTaskStatusToBoardColumn("stopping")).toBe("in_progress");
    expect(mapTaskStatusToBoardColumn("executing")).toBe("in_progress");

    saveTaskBoardState({ scrollTop: 240 });
    vi.mocked(fetchTaskBoard).mockResolvedValueOnce({
      columns: { planned: 0, in_progress: 1, needs_you: 0, waiting: 0, done: 0 },
      items: [
        {
          task_id: "t-comments",
          title: "Review diff comments",
          status: "verifying",
          board_column: "in_progress",
          active_workers: [],
          active_worker_count: 0,
          diff_changed_files: 0,
          open_comment_count: 3,
          elapsed_seconds: 60,
          cost_usd: 0.1,
        },
      ],
    });

    await act(async () => {
      root.render(<TaskBoardPage onOpenTask={vi.fn()} />);
    });

    const openCommentBadge = container.querySelector('[data-card-open-comments="t-comments"]');
    expect(openCommentBadge?.textContent).toMatch(/3/);
    const scrollContainer = container.querySelector<HTMLDivElement>(".overflow-auto");
    expect(scrollContainer?.scrollTop).toBe(240);
  });

  it("renders shared server-serialized task_board fixture with user_gate, standalone work_item, and missing top-level options", async () => {
    const onOpenTask = vi.fn();
    const onOpenWorkItem = vi.fn();
    vi.mocked(fetchTaskBoard).mockResolvedValue(
      dashboardContractSamples.task_board_without_top_level_options as never,
    );

    await act(async () => {
      root.render(<TaskBoardPage onOpenTask={onOpenTask} onOpenWorkItem={onOpenWorkItem} />);
    });

    // Both needs_you cards (work_item without top-level options + user_gate with item_id: null) render cleanly.
    expect(container.textContent).toContain("Approve staging rollout");
    expect(container.textContent).toContain("Approve production cutover tradeoff");
    expect(container.textContent).toContain("Plan Q2 roadmap");

    // Quick decision works even when top-level options is absent and options live under needs_you.asks[0].
    const approveBtn = container.querySelector<HTMLButtonElement>('[data-quick-decision="task-needs-wi:yes"]');
    expect(approveBtn).not.toBeNull();
    await act(async () => {
      approveBtn!.click();
    });
    expect(answerWorkItem).toHaveBeenCalledWith(
      "wi-needs-1",
      [{ ask_id: "ask-rollout", selected: ["yes"] }],
      { expected_version: 2, via: "dashboard" },
    );

    // Search filters against standalone work_item with task_id: null without throwing, and click routes to onOpenWorkItem.
    const searchInput = container.querySelector<HTMLInputElement>('[data-board-search=""]')!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
      setter?.call(searchInput, "roadmap");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const standaloneCard = container.querySelector<HTMLElement>('[data-task-board-card="wi-standalone-1"]')!;
    expect(standaloneCard).not.toBeNull();
    await act(async () => {
      standaloneCard.click();
    });
    expect(onOpenTask).not.toHaveBeenCalled();
    expect(onOpenWorkItem).toHaveBeenCalledWith("wi-standalone-1");
  });
});
