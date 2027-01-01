// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  parseTaskWorkspaceRoute,
  TaskWorkspaceDetailPage,
} from "@/pages/task-workspace-detail";
import { fetchTaskWorkspace } from "@/lib/api-dashboard";
import { fetchTaskConversation, fetchTaskDetail } from "@/lib/api";
import { listLiveWorkers, sendToLiveWorker } from "@/lib/api-live-workers";

vi.mock("@/lib/api-dashboard", async (original) => ({
  ...(await original<typeof import("@/lib/api-dashboard")>()),
  fetchTaskWorkspace: vi.fn(),
}));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchTaskDetail: vi.fn(),
  fetchTaskConversation: vi.fn(),
  sendChatMessage: vi.fn(),
}));
vi.mock("@/lib/api-live-workers", async (original) => ({
  ...(await original<typeof import("@/lib/api-live-workers")>()),
  listLiveWorkers: vi.fn(),
  sendToLiveWorker: vi.fn(),
}));
vi.mock("@/lib/polling", () => ({
  startRealtimeTopic: vi.fn(() => () => {}),
}));
vi.mock("@/components/worktree-live-diff-viewer", () => ({
  WorktreeLiveDiffViewer: () => <div data-mock-diff="">Mock Diff</div>,
}));
vi.mock("@/components/embedded-browser-pane", () => ({
  EmbeddedBrowserPane: () => <div data-mock-browser="">Mock Browser</div>,
}));
vi.mock("@/components/llm-trace-inspector", () => ({
  LlmTraceInspector: ({ taskId, initialRequestId }: { taskId: string; initialRequestId?: string | number | null }) => (
    <div data-mock-trace-inspector={`${taskId}:${initialRequestId ?? ""}`}>Mock Trace Inspector</div>
  ),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("parseTaskWorkspaceRoute", () => {
  it("maps legacy #tasks/:id and #tasks/:id/:legacyTab deep-links cleanly", () => {
    expect(parseTaskWorkspaceRoute("task-123", "")).toEqual({
      taskId: "task-123",
      initialPane: "chat",
      initialInspector: "workers",
      initialRequestId: null,
    });
    expect(parseTaskWorkspaceRoute("task-123/sessions", "")).toEqual({
      taskId: "task-123",
      initialPane: "chat",
      initialInspector: "trace",
      initialRequestId: null,
    });
    expect(parseTaskWorkspaceRoute("task-123/room", "")).toEqual({
      taskId: "task-123",
      initialPane: "chat",
      initialInspector: "collab",
      initialRequestId: null,
    });
    expect(parseTaskWorkspaceRoute("task-123", "pane=diff&inspector=trace&request=req-99")).toEqual({
      taskId: "task-123",
      initialPane: "diff",
      initialInspector: "trace",
      initialRequestId: "req-99",
    });
  });
});

describe("TaskWorkspaceDetailPage", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);

    vi.mocked(fetchTaskWorkspace).mockResolvedValue({
      task_id: "task-99",
      title: "Unified Detail Verification",
      requirement: "Merge legacy views into one workspace",
      status: "running",
      board_column: "in_progress",
      project_id: "proj-1",
      project_name: "Looper",
      bot_name: "Coordinator",
      branch: "codex/v2201-track-b-web",
      work_dir: "/workspace/demo",
      worktree_key: "wt-99",
      execution_host: "devbox-01",
      pr_status: { number: 2726, label: "PR #2726 · CI OK", ci_state: "success" },
      diff_changed_files: 3,
      elapsed_seconds: 180,
      cost_usd: 0.75,
      active_workers: [{ dispatch_id: "disp-1", seat_key: "frontend", state: "working", tool_name: "edit_file" }],
    });
    vi.mocked(fetchTaskDetail).mockResolvedValue(null as never);
    vi.mocked(fetchTaskConversation).mockResolvedValue({ entries: [] } as never);
    vi.mocked(listLiveWorkers).mockResolvedValue({
      task_id: "task-99",
      coordinator_mode: "planner",
      coordinator_session_key: null,
      workers: [
        {
          dispatch_id: "disp-1",
          task_id: "task-99",
          seat_key: "frontend",
          state: "working",
          current_activity: "Editing task-workspace-detail.tsx",
        } as never,
      ],
    });
    vi.mocked(sendToLiveWorker).mockResolvedValue({
      delivery_mode: "steer",
      dispatch_id: "disp-1",
    } as never);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("renders 3-zone IA, switches right inspector tabs, and toggles inspector visibility", async () => {
    const onBack = vi.fn();
    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-99" onBack={onBack} />);
    });

    expect(container.querySelector('[data-task-detail-topbar=""]')?.textContent).toContain("Unified Detail Verification");
    expect(container.querySelector('[data-execution-host-badge=""]')?.textContent).toContain("devbox-01");
    expect(container.querySelector('[data-workbench-four-pane="wt-99"]')).not.toBeNull();
    expect(container.querySelector('[data-inspector-panel="workers"]')).not.toBeNull();

    // Switch to LLM Trace inspector tab
    const traceTab = container.querySelector<HTMLButtonElement>('[data-inspector-tab="trace"]')!;
    await act(async () => {
      traceTab.click();
    });
    expect(container.querySelector('[data-mock-trace-inspector="task-99:"]')).not.toBeNull();

    // Collapse right inspector
    const toggleBtn = container.querySelector<HTMLButtonElement>('[data-toggle-right-inspector=""]')!;
    await act(async () => {
      toggleBtn.click();
    });
    expect(container.querySelector('[data-task-right-inspector=""]')).toBeNull();

    // Back to Dashboard
    const backBtn = container.querySelector<HTMLButtonElement>('[data-back-to-dashboard=""]')!;
    await act(async () => {
      backBtn.click();
    });
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});
