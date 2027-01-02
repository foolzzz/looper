// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  parseTaskWorkspaceRoute,
  TaskWorkspaceDetailPage,
} from "@/pages/task-workspace-detail";
import { fetchTaskWorkspace } from "@/lib/api-dashboard";
import { fetchTaskConversation, fetchTaskDetail, sendChat } from "@/lib/api";
import { listLiveWorkers, sendToLiveWorker } from "@/lib/api-live-workers";
import { callV1, V1Error } from "@/lib/v1";
import dashboardContractSamples from "../../../tests/fixtures/dashboard_contract_samples.json";

vi.mock("@/lib/api-dashboard", async (original) => ({
  ...(await original<typeof import("@/lib/api-dashboard")>()),
  fetchTaskWorkspace: vi.fn(),
}));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchTaskDetail: vi.fn(),
  fetchTaskConversation: vi.fn(),
  sendChat: vi.fn(),
}));
vi.mock("@/lib/v1", async (original) => ({
  ...(await original<typeof import("@/lib/v1")>()),
  callV1: vi.fn(),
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
  WorktreeLiveDiffViewer: ({ remoteHostId }: { remoteHostId?: string | null }) => (
    <div data-mock-diff="" data-remote-host-id={remoteHostId ?? ""}>Mock Diff</div>
  ),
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
    expect(parseTaskWorkspaceRoute("task-123", "pane=diff&inspector=trace&request=99")).toEqual({
      taskId: "task-123",
      initialPane: "diff",
      initialInspector: "trace",
      initialRequestId: 99,
    });
    expect(parseTaskWorkspaceRoute("task-123", "pane=diff&inspector=trace&request=req-99")).toEqual({
      taskId: "task-123",
      initialPane: "diff",
      initialInspector: "trace",
      initialRequestId: null,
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

  it("renders registered execution_host object safely using host name without crashing", async () => {
    vi.mocked(fetchTaskWorkspace).mockResolvedValueOnce({
      task_id: "task-remote",
      title: "Remote Build Task",
      status: "running",
      board_column: "in_progress",
      work_dir: "/remote/repo",
      worktree_key: "wt-remote",
      execution_host: {
        host_id: "host-devbox-01",
        name: "devbox-prod",
        host_kind: "ssh",
        ssh_host: "devbox.internal",
        enabled: true,
      },
      diff_changed_files: 0,
      elapsed_seconds: 60,
      cost_usd: 0.25,
      active_workers: [],
    });

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-remote" onBack={vi.fn()} />);
    });

    const badge = container.querySelector('[data-execution-host-badge=""]');
    expect(badge?.textContent).toContain("devbox-prod");
    expect(badge?.textContent).not.toContain("[object Object]");
  });

  it("renders Needs You payloads without top-level options safely for both work_item and user_gate", async () => {
    vi.mocked(fetchTaskWorkspace).mockResolvedValueOnce({
      task_id: "task-gate",
      title: "Gate Waiting Task",
      status: "waiting_user",
      board_column: "needs_you",
      worktree_key: "wt-gate",
      diff_changed_files: 0,
      elapsed_seconds: 30,
      cost_usd: 0.1,
      active_workers: [],
      needs_you: {
        item_id: null,
        source: "user_gate",
        question: "Confirm production cutover",
        asks: [],
        recommended_index: null,
      } as never,
    });

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-gate" onBack={vi.fn()} />);
    });

    expect(container.textContent).toContain("Confirm production cutover");
  });

  it("sends chat composer messages with a structured target object and message_id", async () => {
    vi.mocked(sendChat).mockResolvedValueOnce({ correlation_id: "corr-123" });

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-99" onBack={vi.fn()} />);
    });

    const input = container.querySelector<HTMLInputElement>('input[aria-label="发送任务消息"], input[aria-label="Send task message"]')!;
    expect(input).not.toBeNull();
    const form = input.closest("form")!;

    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
      setter?.call(input, "Check test failures");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });

    expect(sendChat).toHaveBeenCalledTimes(1);
    const [text, _sessionId, messageId, target] = vi.mocked(sendChat).mock.calls[0];
    expect(text).toBe("Check test failures");
    expect(typeof messageId).toBe("string");
    expect((messageId ?? "").length).toBeGreaterThan(0);
    expect(target).toEqual({ kind: "planner", task_id: "task-99" });
  });

  it("does not fall back to tasks/done when tasks/archive returns 404", async () => {
    vi.mocked(callV1).mockRejectedValueOnce(new V1Error(404, "not_found", "archive endpoint unavailable"));

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-99" onBack={vi.fn()} />);
    });

    const archiveBtn = container.querySelector<HTMLButtonElement>(
      'button[aria-label="归档任务"], button[aria-label="Archive task"]',
    )!;
    expect(archiveBtn).not.toBeNull();

    await act(async () => {
      archiveBtn.click();
    });

    const calledPaths = vi.mocked(callV1).mock.calls.map((c) => c[0]);
    expect(calledPaths).toEqual(["/api/v1/tasks/archive"]);
    expect(calledPaths).not.toContain("/api/v1/tasks/done");
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("archive");
  });

  it("loads conversation events past seq 40 without passing before=40 and maps kind/worker/summary", async () => {
    vi.mocked(fetchTaskConversation).mockResolvedValueOnce({
      events: [
        { seq: 41, worker: "user", kind: "user_message", summary: "Message forty-one", created_at: "2027-01-01T00:01:00Z" },
        { seq: 42, worker: "planner", kind: "assistant_reply", summary: "Reply forty-two", created_at: "2027-01-01T00:02:00Z" },
      ],
      hasMore: false,
    });

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-99" onBack={vi.fn()} />);
    });

    expect(fetchTaskConversation).toHaveBeenCalledWith("task-99", undefined, expect.any(AbortSignal));
    expect(container.textContent).toContain("Message forty-one");
    expect(container.textContent).toContain("Reply forty-two");
  });

  it("isolates per-worker steer drafts and recognizes steered delivery_mode", async () => {
    vi.mocked(listLiveWorkers).mockResolvedValue({
      task_id: "task-99",
      coordinator_mode: "employee",
      coordinator_session_key: null,
      workers: [
        { dispatch_id: "w-1", task_id: "task-99", seat_key: "alpha", state: "working" } as never,
        { dispatch_id: "w-2", task_id: "task-99", seat_key: "beta", state: "working" } as never,
      ],
    });
    vi.mocked(sendToLiveWorker).mockResolvedValueOnce({
      task_id: "task-99",
      to: "w-1",
      matched_dispatches: ["w-1"],
      delivery_mode: "steered",
      interrupt_status: "steered",
      message_id: 1,
    });

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-99" onBack={vi.fn()} />);
    });

    // Open steer form for w-1 and type a draft
    const btn1 = container.querySelector<HTMLButtonElement>('[data-select-steer-worker="w-1"]')!;
    await act(async () => {
      btn1.click();
    });
    const input1 = container.querySelector<HTMLInputElement>('[data-inspector-worker="w-1"] input')!;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    await act(async () => {
      setter?.call(input1, "Focus on auth");
      input1.dispatchEvent(new Event("input", { bubbles: true }));
    });

    // Switch to w-2 -> draft must NOT leak from w-1
    const btn2 = container.querySelector<HTMLButtonElement>('[data-select-steer-worker="w-2"]')!;
    await act(async () => {
      btn2.click();
    });
    const input2 = container.querySelector<HTMLInputElement>('[data-inspector-worker="w-2"] input')!;
    expect(input2.value).toBe("");

    // Switch back to w-1 -> original draft is preserved and submitting shows steered feedback
    await act(async () => {
      btn1.click();
    });
    const form1 = container.querySelector<HTMLFormElement>('[data-inspector-worker="w-1"] form')!;
    await act(async () => {
      form1.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });

    const w1Card = container.querySelector('[data-inspector-worker="w-1"]')!;
    expect(w1Card.textContent).toMatch(/实时纠偏|mid-turn steer/i);
  });

  it("opens requested initialPane on first mount and resets stale workspace when taskId changes", async () => {
    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-99" initialPane="diff" onBack={vi.fn()} />);
    });
    expect(container.querySelector('[data-mock-diff=""]')).not.toBeNull();

    // Switch taskId while next fetch is pending -> old title must not remain interactive
    vi.mocked(fetchTaskWorkspace).mockImplementationOnce(() => new Promise(() => {}));
    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-100" onBack={vi.fn()} />);
    });
    expect(container.textContent).not.toContain("Unified Detail Verification");
  });

  it("renders shared server-serialized task_workspace fixtures with execution_host object and user_gate without top-level options", async () => {
    vi.mocked(fetchTaskWorkspace).mockResolvedValueOnce(
      dashboardContractSamples.task_workspace_remote_host as never,
    );

    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-needs-wi" initialPane="diff" onBack={vi.fn()} />);
    });

    const hostBadge = container.querySelector('[data-execution-host-badge=""]');
    expect(hostBadge?.textContent).toContain("devbox-prod");
    expect(hostBadge?.textContent).not.toContain("[object Object]");
    const diffPane = container.querySelector('[data-mock-diff=""]');
    expect(diffPane?.getAttribute("data-remote-host-id")).toBe("host-devbox-01");

    vi.mocked(fetchTaskWorkspace).mockResolvedValueOnce(
      dashboardContractSamples.task_workspace_user_gate_without_top_level_options as never,
    );
    await act(async () => {
      root.render(<TaskWorkspaceDetailPage taskId="task-needs-gate" onBack={vi.fn()} />);
    });
    expect(container.textContent).toContain("Approve production cutover tradeoff");
  });
});
