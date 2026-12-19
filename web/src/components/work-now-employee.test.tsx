import { describe, expect, it } from "vitest";
import { nowCopy } from "./work-now";
import type { TaskDetail } from "@/lib/api";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";

function makeTask(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    task_id: "task-emp-ui",
    name: "Review PR #34",
    title: "Review PR #34",
    requirement: "Review PR",
    status: "executing",
    group: "in_progress",
    phase: "pending",
    coordinator_mode: "employee",
    created_at: "2026-12-18T23:17:00Z",
    steps: [],
    gates: [],
    waits: [],
    progress: [],
    journal: [],
    roles: [],
    ...overrides,
  } as TaskDetail;
}

function makeWorker(overrides: Partial<LiveWorkerSummary> = {}): LiveWorkerSummary {
  return {
    dispatch_id: "lw-1",
    task_id: "task-emp-ui",
    manager_id: "manager",
    seat_key: "rev_1",
    role_kind: "work",
    role_key: "rev_1",
    role_charter: "",
    title: "rev_1",
    state: "working",
    transport_mode: "duplex_chat",
    worktree_mode: "shared",
    work_dir: "/tmp/ws",
    owned_paths: [],
    turn_count: 1,
    cached_input_tokens: 0,
    total_input_tokens: 0,
    cache_hit_ratio: 0,
    review_mode: "async",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: null,
    last_summary: "",
    files_modified: [],
    keep_open: false,
    idle_expires_at: null,
    created_at: "2026-12-18T23:17:53Z",
    updated_at: "2026-12-18T23:18:00Z",
    ended_at: null,
    ...overrides,
  };
}

describe("WorkNow employee mode UX", () => {
  it("never exposes raw '阶段 pending' for executing employee tasks and shows live worker counts", () => {
    const task = makeTask();
    const workers = [
      makeWorker({ dispatch_id: "lw-1", seat_key: "rev_1", state: "failed", last_outcome: "failed", last_summary: "credential missing" }),
      makeWorker({ dispatch_id: "lw-2", seat_key: "rev_2", state: "failed", last_outcome: "failed", last_summary: "" }),
      makeWorker({ dispatch_id: "lw-3", seat_key: "rev_3", state: "working", last_outcome: null }),
    ];
    const copy = nowCopy(task, [], workers);
    expect(copy.state).not.toContain("pending");
    expect(copy.state).toContain("数字员工协作中");
    expect(copy.state).toContain("1 位运行中");
    expect(copy.state).toContain("2 位失败");
  });

  it("shows worker summary and conclusion fallback for stopped employee tasks with empty chat history", () => {
    const task = makeTask({ status: "stopped", group: "attention" });
    const workers = [
      makeWorker({ dispatch_id: "lw-1", seat_key: "rev_1", state: "failed", last_outcome: "failed", last_summary: "auth failed" }),
      makeWorker({
        dispatch_id: "lw-3",
        seat_key: "rev_3",
        state: "released",
        last_outcome: "succeeded",
        last_summary: "评审已完成，无阻塞问题。",
        updated_at: "2026-12-18T23:43:50Z",
      }),
    ];
    const copy = nowCopy(task, [], workers);
    expect(copy.state).toBe("任务已停止（1 位已完成 · 1 位失败）");
    expect(copy.conclusion).toContain("@rev_3");
    expect(copy.conclusion).toContain("评审已完成，无阻塞问题。");
  });

  it("prefers coordinator assistant message over worker summary when available", () => {
    const task = makeTask();
    const workers = [
      makeWorker({ dispatch_id: "lw-3", seat_key: "rev_3", state: "released", last_outcome: "succeeded", last_summary: "worker note" }),
    ];
    const copy = nowCopy(task, [{ id: "emp-1:reply", role: "assistant", content: "已完成首轮交叉评审并自动 approve。" }], workers);
    expect(copy.conclusion).toBe("已完成首轮交叉评审并自动 approve。");
  });

  it("never misclassifies released or idle workers without succeeded outcome as completed", () => {
    const task = makeTask({ status: "stopped", group: "attention" });
    const workers = [
      makeWorker({ dispatch_id: "lw-1", seat_key: "rev_1", state: "released", last_outcome: null, last_summary: "" }),
      makeWorker({ dispatch_id: "lw-2", seat_key: "rev_2", state: "stopping", last_outcome: null, last_summary: "" }),
      makeWorker({ dispatch_id: "lw-3", seat_key: "rev_3", state: "idle", last_outcome: null, last_summary: "" }),
    ];
    const copyZh = nowCopy(task, [], workers, "zh");
    expect(copyZh.state).not.toContain("已完成");
    expect(copyZh.state).toContain("1 位停止中");
    expect(copyZh.state).toContain("1 位已释放");
    expect(copyZh.state).toContain("1 位待命");

    const copyEn = nowCopy(task, [], workers, "en");
    expect(copyEn.state).toBe("Task stopped (1 stopping · 1 released · 1 idle)");
  });

  it("supports English locale for employee collaboration state and ignores workers from another task", () => {
    const plannerTask = makeTask({ task_id: "task-planner-2", coordinator_mode: "planner", status: "executing", phase: "executing" });
    const foreignWorkers = [
      makeWorker({ dispatch_id: "lw-other", task_id: "task-emp-ui", seat_key: "rev_1", state: "working" }),
    ];
    const plannerCopy = nowCopy(plannerTask, [], foreignWorkers, "zh");
    expect(plannerCopy.state).not.toContain("数字员工");

    const empTask = makeTask();
    const empWorkers = [
      makeWorker({ dispatch_id: "lw-1", seat_key: "rev_1", state: "working", last_outcome: null }),
      makeWorker({ dispatch_id: "lw-2", seat_key: "rev_2", state: "failed", last_outcome: "failed", last_summary: "401" }),
    ];
    const copyEn = nowCopy(empTask, [], empWorkers, "en");
    expect(copyEn.state).toBe("Digital employees collaborating: 1 running · 1 failed");
    expect(copyEn.conclusion).toBe("@rev_2: 401");
  });

  it("prioritizes failed worker summary for failed tasks even when another worker succeeded", () => {
    const failedTask = makeTask({ status: "failed", group: "attention", error: "fatal" });
    const workers = [
      makeWorker({ dispatch_id: "lw-ok", seat_key: "rev_1", state: "released", last_outcome: "succeeded", last_summary: "looks good", updated_at: "" }),
      makeWorker({ dispatch_id: "lw-err", seat_key: "rev_2", state: "failed", last_outcome: "failed", last_summary: "401 Unauthorized", updated_at: "" }),
    ];
    const copy = nowCopy(failedTask, [], workers, "en");
    expect(copy.conclusion).toBe("@rev_2: 401 Unauthorized");
  });
});
