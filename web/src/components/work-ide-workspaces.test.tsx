// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkIdeTabBar } from "@/components/work-ide-tab-bar";
import { WorkFleetPulseBar } from "@/components/work-fleet-pulse-bar";
import { buildWorkerHierarchy, WorkSessionTree } from "@/components/work-session-tree";
import type { FleetPulseResponse, LiveWorkerSummary } from "@/lib/api-live-workers";
import {
  closeWorkspaceTab,
  createEmptyWorkspaceTabsState,
  loadWorkspaceTabsState,
  MAX_OPEN_TABS,
  openWorkspaceTab,
  saveWorkspaceTabsState,
  setWorkspaceLayout,
  syncFleetStatesToTabs,
  WORKSPACE_TABS_STORAGE_KEY,
} from "@/lib/workspace-tabs-store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const hubSubscribers = new Set<(topic: string, data: Record<string, unknown>) => void>();

vi.mock("@/lib/realtime-hub", () => ({
  realtimeHub: {
    subscribe: (_topics: readonly string[], handler: (topic: string, data: Record<string, unknown>) => void) => {
      hubSubscribers.add(handler);
      return () => {
        hubSubscribers.delete(handler);
      };
    },
  },
}));

const fetchFleetPulseMock = vi.fn();

vi.mock("@/lib/api-live-workers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api-live-workers")>();
  return {
    ...actual,
    fetchFleetPulse: (...args: unknown[]) => fetchFleetPulseMock(...args),
  };
});

let host: HTMLDivElement;
let root: Root;

async function settle(rounds = 6) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function emitRealtime(topic: string, data: Record<string, unknown>) {
  act(() => {
    for (const cb of [...hubSubscribers]) {
      cb(topic, data);
    }
  });
}

function makeWorker(overrides: Partial<LiveWorkerSummary> = {}): LiveWorkerSummary {
  return {
    dispatch_id: "lw-1",
    task_id: "task-1",
    manager_id: "manager",
    seat_key: "backend",
    role_kind: "work",
    role_key: "worker",
    role_charter: "",
    title: "Backend",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "worktree",
    work_dir: "/tmp/wt-backend",
    owned_paths: ["looper/"],
    turn_count: 1,
    cached_input_tokens: 0,
    total_input_tokens: 100,
    cache_hit_ratio: 0,
    review_mode: "async",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: null,
    last_summary: null,
    files_modified: [],
    keep_open: false,
    idle_expires_at: null,
    created_at: "2026-12-22T00:00:00Z",
    updated_at: "2026-12-22T00:00:00Z",
    ended_at: null,
    current_activity: "pytest tests/test_api.py",
    current_activity_kind: "tool",
    current_activity_started_at: new Date(Date.now() - 12_000).toISOString(),
    ...overrides,
  };
}

describe("workspace-tabs-store", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("persists tabs, promotes single -> split-2 on side-pane open, and caps at 12 tabs", () => {
    let state = createEmptyWorkspaceTabsState();
    state = openWorkspaceTab(state, {
      id: "manager",
      sub: "manager",
      title: "Secretary",
      pinned: true,
      lastVisitedAt: 100,
    });
    expect(state.layout).toBe("single");
    expect(state.paneIds).toEqual(["manager"]);

    state = openWorkspaceTab(
      state,
      { id: "task/t-1", sub: "task/t-1", title: "Task 1", runtimeState: "working", lastVisitedAt: 200 },
      { openInSidePane: true },
    );
    expect(state.layout).toBe("split-2");
    expect(state.paneIds).toEqual(["manager", "task/t-1"]);

    for (let i = 2; i <= MAX_OPEN_TABS + 3; i++) {
      state = openWorkspaceTab(state, {
        id: `task/t-${i}`,
        sub: `task/t-${i}`,
        title: `Task ${i}`,
        lastVisitedAt: 200 + i * 10,
      });
    }
    expect(state.tabs).toHaveLength(MAX_OPEN_TABS);
    // Pinned tab survives eviction
    expect(state.tabs.some((t) => t.id === "manager")).toBe(true);

    state = setWorkspaceLayout(state, "grid-4");
    expect(state.layout).toBe("grid-4");
    expect(state.paneIds).toHaveLength(4);

    const closingId = state.paneIds[1];
    state = closeWorkspaceTab(state, closingId);
    expect(state.tabs.some((t) => t.id === closingId)).toBe(false);

    state = syncFleetStatesToTabs(state, new Map([["manager", "needs_you"]]));
    expect(state.tabs.find((t) => t.id === "manager")?.runtimeState).toBe("needs_you");

    saveWorkspaceTabsState(state);
    expect(window.localStorage.getItem(WORKSPACE_TABS_STORAGE_KEY)).toBeTruthy();
    const restored = loadWorkspaceTabsState();
    expect(restored.layout).toBe("grid-4");
    expect(restored.tabs.length).toBe(state.tabs.length);
  });
});

describe("WorkIdeTabBar, WorkFleetPulseBar, and inline worker micro-status", () => {
  beforeEach(() => {
    hubSubscribers.clear();
    fetchFleetPulseMock.mockReset();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    host.remove();
  });

  it("renders IDE tabs, status dots, layout switcher, and forwards click / Shift+Click / close", async () => {
    const onSelectTab = vi.fn();
    const onCloseTab = vi.fn();
    const onNewTab = vi.fn();
    const onChangeLayout = vi.fn();
    const onPopoutTab = vi.fn();

    await act(async () => {
      root.render(
        <WorkIdeTabBar
          tabs={[
            { id: "manager", sub: "manager", title: "秘书", runtimeState: "working", lastVisitedAt: 200 },
            { id: "task/t-1", sub: "task/t-1", title: "修 Bug", runtimeState: "needs_you", unread: true, lastVisitedAt: 100 },
          ]}
          activeTabId="manager"
          visiblePaneIds={["manager"]}
          layout="single"
          onSelectTab={onSelectTab}
          onCloseTab={onCloseTab}
          onNewTab={onNewTab}
          onChangeLayout={onChangeLayout}
          onPopoutTab={onPopoutTab}
        />,
      );
    });

    expect(host.querySelector("[data-work-ide-tabbar]")).toBeTruthy();
    const workingIndicator = host.querySelector('[data-ide-tab-dot="working"]');
    expect(workingIndicator?.tagName.toLowerCase()).toBe("svg");
    expect(workingIndicator?.getAttribute("class")).toContain("animate-spin");
    expect(workingIndicator?.getAttribute("class")).not.toContain("bg-success");
    expect(host.querySelector('[data-ide-tab-dot="needs_you"]')?.className).toContain("bg-warning");

    const secondTab = host.querySelector('[data-ide-tab="task/t-1"] button[role="tab"]') as HTMLButtonElement;
    expect(secondTab).toBeTruthy();
    act(() => {
      secondTab.dispatchEvent(new MouseEvent("click", { bubbles: true, shiftKey: true }));
    });
    expect(onSelectTab).toHaveBeenCalledWith(
      expect.objectContaining({ id: "task/t-1" }),
      { openInSidePane: true },
    );

    const closeBtn = host.querySelector('[data-ide-tab-close="task/t-1"]') as HTMLButtonElement;
    act(() => {
      closeBtn.click();
    });
    expect(onCloseTab).toHaveBeenCalledWith("task/t-1");

    const newBtn = host.querySelector("[data-ide-new-tab]") as HTMLButtonElement;
    act(() => {
      newBtn.click();
    });
    expect(onNewTab).toHaveBeenCalledTimes(1);

    const gridBtn = host.querySelector('[data-ide-layout="grid-4"]') as HTMLButtonElement;
    act(() => {
      gridBtn.click();
    });
    expect(onChangeLayout).toHaveBeenCalledWith("grid-4");

    const popoutBtn = host.querySelector("[data-ide-popout]") as HTMLButtonElement;
    act(() => {
      popoutBtn.click();
    });
    expect(onPopoutTab).toHaveBeenCalledWith(expect.objectContaining({ id: "manager" }));
  });

  it("renders live fleet capsules from fleet.pulse, updates on SSE delta, and supports Shift+Click split", async () => {
    const pulse: FleetPulseResponse = {
      server_time: "2026-12-22T00:00:15Z",
      summary: {
        working_sessions: 1,
        active_workers: 1,
        needs_you_sessions: 0,
        waiting_gates: 1,
      },
      active_sessions: [],
      active_workers: [
        {
          dispatch_id: "lw-42",
          task_id: "task-9",
          manager_id: "manager",
          bot_name: "DevBot",
          coordinator_session_key: "task:web:task-9",
          chat_session_id: null,
          seat_key: "frontend",
          role_kind: "work",
          role_key: "worker",
          title: "Frontend",
          state: "working",
          work_dir: "/tmp/wt-fe",
          worktree_mode: "worktree",
          project_id: "proj-1",
          parent_dispatch_id: null,
          tree_depth: 1,
          current_activity: "npm run build",
          current_activity_kind: "tool",
          current_activity_started_at: new Date(Date.now() - 8_000).toISOString(),
          updated_at: "2026-12-22T00:00:10Z",
        },
      ],
    };
    fetchFleetPulseMock.mockResolvedValue(pulse);

    const onSelectWorker = vi.fn();
    const onOpenGates = vi.fn();

    await act(async () => {
      root.render(
        <WorkFleetPulseBar onSelectWorker={onSelectWorker} onOpenGates={onOpenGates} />,
      );
    });
    await settle();

    const capsule = host.querySelector('[data-fleet-worker-capsule="lw-42"]') as HTMLButtonElement;
    expect(capsule).toBeTruthy();
    expect(capsule.textContent).toContain("npm run build");

    emitRealtime("live_worker.delta", {
      type: "live_worker.delta",
      task_id: "task-9",
      dispatch_id: "lw-42",
      seat_key: "frontend",
      kind: "tool_start",
      text: "vitest run",
      meta: { label: "vitest run" },
    });
    await settle(2);
    expect(capsule.textContent).toContain("vitest run");

    act(() => {
      capsule.dispatchEvent(new MouseEvent("click", { bubbles: true, shiftKey: false }));
    });
    expect(onSelectWorker).toHaveBeenLastCalledWith(
      expect.objectContaining({ dispatch_id: "lw-42" }),
      { openInSidePane: false },
    );

    act(() => {
      capsule.dispatchEvent(new MouseEvent("click", { bubbles: true, shiftKey: true }));
    });
    expect(onSelectWorker).toHaveBeenLastCalledWith(
      expect.objectContaining({ dispatch_id: "lw-42" }),
      { openInSidePane: true },
    );

    const gateBtn = host.querySelector("[data-fleet-gates-badge]") as HTMLButtonElement;
    act(() => {
      gateBtn.click();
    });
    expect(onOpenGates).toHaveBeenCalledTimes(1);
  });

  it("stays silently empty when fleet.pulse is unsupported (404)", async () => {
    fetchFleetPulseMock.mockResolvedValue(null);
    await act(async () => {
      root.render(<WorkFleetPulseBar onSelectWorker={vi.fn()} />);
    });
    await settle();
    expect(fetchFleetPulseMock).toHaveBeenCalledTimes(1);
    expect(host.querySelector("[data-work-fleet-pulse]")).toBeNull();
  });

  it("renders inline worker micro-activity in WorkSessionTree and updates live via realtimeHub", async () => {
    const nodes = buildWorkerHierarchy([makeWorker()]);
    await act(async () => {
      root.render(<WorkSessionTree nodes={nodes} taskId="task-1" />);
    });

    expect(host.querySelector('[data-worker-micro-activity="lw-1"]')?.textContent).toContain(
      "pytest tests/test_api.py",
    );

    emitRealtime("live_worker.delta", {
      type: "live_worker.delta",
      task_id: "task-1",
      dispatch_id: "lw-1",
      seat_key: "backend",
      kind: "tool_start",
      text: "edit fleet_pulse.py",
      meta: { label: "edit fleet_pulse.py" },
    });
    await settle(2);
    expect(host.querySelector('[data-worker-micro-activity="lw-1"]')?.textContent).toContain(
      "edit fleet_pulse.py",
    );

    emitRealtime("live_worker.delta", {
      type: "live_worker.delta",
      task_id: "task-1",
      dispatch_id: "lw-1",
      seat_key: "backend",
      kind: "done",
      text: "",
    });
    await settle(2);
    expect(host.querySelector('[data-worker-micro-activity="lw-1"]')).toBeNull();
  });
});
