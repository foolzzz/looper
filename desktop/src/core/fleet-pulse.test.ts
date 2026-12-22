import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  FleetPulseStore,
  buildSessionRouteHash,
  buildWorkerRouteHash,
  formatFleetElapsed,
  parseFleetPulseResponse,
} from "./fleet-pulse";

describe("fleet-pulse", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("parses /api/v1/fleet/pulse responses and builds route hashes", () => {
    const raw = JSON.stringify({
      status: "ok",
      result: {
        server_time: "2026-12-22T00:00:10Z",
        summary: {
          working_sessions: 1,
          active_workers: 2,
          needs_you_sessions: 1,
          waiting_gates: 1,
        },
        active_sessions: [
          {
            bot_id: "manager",
            bot_name: "Secretary",
            session_key: "task:web:t-1",
            chat_session_id: "task-chat:t-1",
            kind: "task",
            title: "Ship Wave E",
            project_id: "p-1",
            project_name: "Looper",
            runtime_state: "working",
            status: "working",
            legacy_task_id: "t-1",
            waiting_gates: 1,
            active_worker_count: 2,
            total_worker_count: 2,
            last_active_at: "2026-12-22T00:00:08Z",
          },
        ],
        active_workers: [
          {
            dispatch_id: "lw-idle",
            task_id: "t-1",
            manager_id: "manager",
            bot_name: "Secretary",
            seat_key: "reviewer",
            role_kind: "review",
            role_key: "reviewer",
            title: "Reviewer",
            state: "idle",
            work_dir: "/tmp/wt",
            worktree_mode: "worktree",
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
            seat_key: "backend",
            role_kind: "work",
            role_key: "worker",
            title: "Backend",
            state: "working",
            work_dir: "/tmp/wt",
            worktree_mode: "worktree",
            current_activity: "pytest tests/test_fleet.py",
            current_activity_kind: "tool",
            current_activity_started_at: "2026-12-22T00:00:00Z",
            updated_at: "2026-12-22T00:00:09Z",
          },
        ],
      },
    });

    const snap = parseFleetPulseResponse(raw);
    expect(snap).not.toBeNull();
    expect(snap!.summary.waitingGates).toBe(1);
    // Working worker sorted ahead of idle worker
    expect(snap!.activeWorkers.map((w) => w.dispatchId)).toEqual(["lw-run", "lw-idle"]);
    expect(buildWorkerRouteHash(snap!.activeWorkers[0])).toBe("#work/task/t-1/agent/live-lw-run");
    expect(buildSessionRouteHash(snap!.activeSessions[0])).toBe("#work/task/t-1");
    expect(formatFleetElapsed("2026-12-22T00:00:00Z", Date.parse("2026-12-22T00:00:14Z"))).toBe("14s");
    expect(formatFleetElapsed("2026-12-22T00:00:00Z", Date.parse("2026-12-22T00:03:05Z"))).toBe("3m");
  });

  it("coalesces rapid live_worker.delta events into a single 250ms IPC push", () => {
    const emitted: Array<{ activity: string | null; count: number }> = [];
    const store = new FleetPulseStore({
      coalesceMs: 250,
      onEmit: (snap) => {
        emitted.push({
          activity: snap.activeWorkers[0]?.currentActivity ?? null,
          count: snap.activeWorkers.length,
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
          seat_key: "ui",
          role_kind: "work",
          role_key: "worker",
          title: "UI",
          state: "working",
          work_dir: "/tmp/repo",
          worktree_mode: "worktree",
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
    expect(emitted[0]).toEqual({ activity: "vitest run #49", count: 1 });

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
    expect(emitted[1]).toEqual({ activity: null, count: 0 });

    // Gate/task changes request a resync
    expect(store.ingestEvent({ type: "gate.changed", data: {} })).toEqual({ shouldResync: true });
    expect(store.ingestEvent({ type: "task.changed", data: {} })).toEqual({ shouldResync: true });

    store.dispose();
  });
});
