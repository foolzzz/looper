import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  FleetPulseStore,
  buildFleetSessionTree,
  buildSessionRouteHash,
  buildWorkerRouteHash,
  flattenWorkerTree,
  formatBotDisplayName,
  formatFleetElapsed,
  formatWorkerSeatLabel,
  parseFleetPulseResponse,
} from "./fleet-pulse";

describe("fleet-pulse", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("parses full /api/v1/fleet/pulse schema including worktree paths and recursive tree fields", () => {
    const raw = JSON.stringify({
      status: "ok",
      result: {
        server_time: "2026-12-22T00:00:10Z",
        summary: {
          working_sessions: 1,
          active_workers: 3,
          needs_you_sessions: 1,
          waiting_gates: 1,
        },
        active_sessions: [
          {
            bot_id: "manager",
            bot_name: "Manager",
            session_key: "task:web:t-1",
            chat_session_id: "task-chat:t-1",
            kind: "task",
            title: "Ship IDE Workspaces",
            project_id: "p-1",
            project_name: "Looper",
            runtime_state: "working",
            status: "working",
            legacy_task_id: "t-1",
            task_status: "running",
            primary_work_dir: "/tmp/repo",
            worktree_path: "/tmp/repo-wt-1",
            waiting_gates: 1,
            active_worker_count: 3,
            total_worker_count: 3,
            last_active_at: "2026-12-22T00:00:08Z",
          },
        ],
        active_workers: [
          {
            dispatch_id: "lw-idle",
            task_id: "t-1",
            manager_id: "manager",
            bot_name: "Secretary",
            coordinator_session_key: "task:web:t-1",
            seat_key: "reviewer",
            role_kind: "review",
            role_key: "reviewer",
            title: "Reviewer",
            state: "idle",
            work_dir: "/tmp/wt-rev",
            worktree_mode: "worktree",
            parent_dispatch_id: null,
            tree_depth: 1,
            current_activity: null,
            current_activity_kind: "idle",
            current_activity_started_at: null,
            updated_at: "2026-12-22T00:00:05Z",
          },
          {
            dispatch_id: "lw-run",
            task_id: "t-1",
            manager_id: "manager",
            bot_name: "Secretary",
            coordinator_session_key: "task:web:t-1",
            seat_key: "backend",
            role_kind: "work",
            role_key: "worker",
            title: "Backend",
            state: "working",
            work_dir: "/tmp/wt-backend",
            worktree_mode: "worktree",
            parent_dispatch_id: null,
            tree_depth: 1,
            current_activity: "pytest tests/test_fleet.py",
            current_activity_kind: "tool",
            current_activity_started_at: "2026-12-22T00:00:00Z",
            updated_at: "2026-12-22T00:00:09Z",
          },
          {
            dispatch_id: "lw-child",
            task_id: "t-1",
            manager_id: "manager",
            bot_name: "Secretary",
            coordinator_session_key: "task:web:t-1",
            seat_key: "migrator",
            role_kind: "work",
            role_key: "worker",
            title: "Migrator",
            state: "working",
            work_dir: "/tmp/wt-child",
            worktree_mode: "worktree",
            parent_dispatch_id: "lw-run",
            tree_depth: 2,
            current_activity: "Checking SQL schema",
            current_activity_kind: "thinking",
            current_activity_started_at: "2026-12-22T00:00:04Z",
            updated_at: "2026-12-22T00:00:09Z",
          },
        ],
      },
    });

    const snap = parseFleetPulseResponse(raw);
    expect(snap).not.toBeNull();
    expect(snap!.summary.waitingGates).toBe(1);
    expect(snap!.activeSessions[0]).toMatchObject({
      taskStatus: "running",
      primaryWorkDir: "/tmp/repo",
      worktreePath: "/tmp/repo-wt-1",
    });
    expect(snap!.activeWorkers[0]).toMatchObject({
      dispatchId: "lw-run",
      parentDispatchId: null,
      treeDepth: 1,
    });
    const childWorker = snap!.activeWorkers.find((w) => w.dispatchId === "lw-child");
    expect(childWorker).toMatchObject({
      parentDispatchId: "lw-run",
      treeDepth: 2,
      currentActivityKind: "thinking",
    });

    // Recursive Bot Session -> Worker Tree
    const groups = buildFleetSessionTree(snap!);
    expect(groups).toHaveLength(1);
    expect(groups[0].resolvedWorkDir).toBe("/tmp/repo-wt-1");
    expect(groups[0].workingWorkers).toBe(2);
    expect(groups[0].workers.map((n) => n.worker.dispatchId)).toEqual(["lw-run", "lw-idle"]);
    expect(groups[0].workers[0].children).toHaveLength(1);
    expect(groups[0].workers[0].children[0]).toMatchObject({
      depth: 2,
      resolvedWorkDir: "/tmp/wt-child",
    });

    const flat = flattenWorkerTree(groups[0].workers);
    expect(flat.map((item) => [item.node.worker.seatKey, item.depth])).toEqual([
      ["backend", 1],
      ["migrator", 2],
      ["reviewer", 1],
    ]);

    expect(buildWorkerRouteHash(snap!.activeWorkers[0])).toBe("#work/task/t-1/agent/live-lw-run");
    expect(buildSessionRouteHash(snap!.activeSessions[0])).toBe("#work/task/t-1");
    expect(formatFleetElapsed("2026-12-22T00:00:00Z", Date.parse("2026-12-22T00:00:14Z"))).toBe("14s");
    expect(formatFleetElapsed("2026-12-22T00:00:00Z", Date.parse("2026-12-22T00:03:05Z"))).toBe("3m");
  });

  it("handles cyclic parent_dispatch_id, orphan workers, and unified Bot/Worker terminology safely", () => {
    expect(formatBotDisplayName("manager", "Manager", "zh")).toBe("秘书");
    expect(formatBotDisplayName("manager", "管家", "en")).toBe("Secretary");
    expect(formatBotDisplayName("manager", "数字员工", "zh")).toBe("秘书");
    expect(formatBotDisplayName("devbot", "DevBot", "zh")).toBe("DevBot");
    expect(formatWorkerSeatLabel("backend")).toBe("@backend");
    expect(formatWorkerSeatLabel("@@reviewer")).toBe("@reviewer");

    const raw = JSON.stringify({
      status: "ok",
      result: {
        server_time: "2026-12-22T00:00:10Z",
        summary: { working_sessions: 0, active_workers: 2, needs_you_sessions: 0, waiting_gates: 0 },
        active_sessions: [],
        active_workers: [
          {
            dispatch_id: "lw-a",
            task_id: null,
            manager_id: "devbot",
            bot_name: "DevBot",
            coordinator_session_key: "workspace:web:ws-1",
            seat_key: "alpha",
            role_kind: "work",
            role_key: "worker",
            title: "Alpha",
            state: "working",
            work_dir: "/tmp/wt-a",
            worktree_mode: "worktree",
            parent_dispatch_id: "lw-b",
            tree_depth: 2,
            current_activity: "Editing",
            current_activity_kind: "assistant",
            current_activity_started_at: "2026-12-22T00:00:01Z",
          },
          {
            dispatch_id: "lw-b",
            task_id: null,
            manager_id: "devbot",
            bot_name: "DevBot",
            coordinator_session_key: "workspace:web:ws-1",
            seat_key: "beta",
            role_kind: "work",
            role_key: "worker",
            title: "Beta",
            state: "working",
            work_dir: "/tmp/wt-b",
            worktree_mode: "worktree",
            parent_dispatch_id: "lw-a",
            tree_depth: 9,
            current_activity: "Testing",
            current_activity_kind: "tool",
            current_activity_started_at: "2026-12-22T00:00:02Z",
          },
        ],
      },
    });
    const snap = parseFleetPulseResponse(raw)!;
    // tree_depth is clamped to [1, 4]
    expect(snap.activeWorkers.find((w) => w.dispatchId === "lw-b")?.treeDepth).toBe(4);
    const groups = buildFleetSessionTree(snap);
    expect(groups).toHaveLength(1);
    expect(groups[0].session).toBeNull();
    expect(groups[0].resolvedWorkDir).toBe("/tmp/wt-a");
    expect(flattenWorkerTree(groups[0].workers)).toHaveLength(2);
  });

  it("coalesces rapid live_worker.delta events and preserves tree metadata on state updates", () => {
    const emitted: Array<{ activity: string | null; count: number; depth?: number; parent?: string | null }> = [];
    const store = new FleetPulseStore({
      coalesceMs: 250,
      onEmit: (snap) => {
        emitted.push({
          activity: snap.activeWorkers[0]?.currentActivity ?? null,
          count: snap.activeWorkers.length,
          depth: snap.activeWorkers[0]?.treeDepth,
          parent: snap.activeWorkers[0]?.parentDispatchId,
        });
      },
    });

    store.ingestEvent({
      type: "live_worker.state",
      data: {
        dispatch_id: "lw-1",
        task_id: "t-1",
        seat_key: "ui",
        state: "working",
        worker: {
          dispatch_id: "lw-1",
          task_id: "t-1",
          manager_id: "manager",
          coordinator_session_key: "task:web:t-1",
          seat_key: "ui",
          role_kind: "work",
          role_key: "worker",
          title: "UI",
          state: "working",
          work_dir: "/tmp/repo",
          worktree_mode: "worktree",
          parent_dispatch_id: "lw-root",
          tree_depth: 2,
          current_activity: "starting",
          current_activity_kind: "thinking",
          current_activity_started_at: "2026-12-22T00:00:00Z",
        },
      },
    });

    for (let i = 0; i < 50; i++) {
      store.ingestEvent({
        type: "live_worker.delta",
        data: {
          dispatch_id: "lw-1",
          task_id: "t-1",
          seat_key: "ui",
          kind: "tool_start",
          text: `step-${i}`,
          meta: { label: `vitest run #${i}` },
        },
      });
    }

    // Not emitted synchronously yet (coalescing window active)
    expect(emitted).toHaveLength(0);

    vi.advanceTimersByTime(250);
    expect(emitted).toHaveLength(1);
    expect(emitted[0]).toEqual({
      activity: "vitest run #49",
      count: 1,
      depth: 2,
      parent: "lw-root",
    });

    // Terminal state removes the worker
    store.ingestEvent({
      type: "live_worker.state",
      data: {
        dispatch_id: "lw-1",
        task_id: "t-1",
        state: "released",
      },
    });
    vi.advanceTimersByTime(250);
    expect(emitted).toHaveLength(2);
    expect(emitted[1]).toEqual({ activity: null, count: 0, depth: undefined, parent: undefined });

    // Gate/task changes request a resync
    expect(store.ingestEvent({ type: "gate.changed", data: {} })).toEqual({ shouldResync: true });
    expect(store.ingestEvent({ type: "task.changed", data: {} })).toEqual({ shouldResync: true });

    // Structured tool_start / tool_end metadata formatting
    store.ingestEvent({
      type: "live_worker.delta",
      data: {
        dispatch_id: "lw-2",
        task_id: "t-2",
        seat_key: "coder",
        kind: "tool_start",
        text: "",
        meta: {
          tool_call_id: "tc-1",
          tool_name: "Bash",
          args_summary: "npm test",
        },
      },
    });
    vi.advanceTimersByTime(250);
    expect(store.getSnapshot().activeWorkers.find((w) => w.dispatchId === "lw-2")?.currentActivity).toBe(
      "Bash · npm test",
    );

    store.ingestEvent({
      type: "live_worker.delta",
      data: {
        dispatch_id: "lw-2",
        task_id: "t-2",
        seat_key: "coder",
        kind: "tool_end",
        text: "",
        meta: {
          tool_call_id: "tc-1",
          tool_name: "Bash",
          args_summary: "npm test",
          elapsed_ms: 142,
        },
      },
    });
    vi.advanceTimersByTime(250);
    expect(store.getSnapshot().activeWorkers.find((w) => w.dispatchId === "lw-2")?.currentActivity).toBe(
      "Bash · npm test (142ms)",
    );

    store.dispose();
  });
});
