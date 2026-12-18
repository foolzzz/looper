// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  WorkDelegationCapsules,
  extractDelegationCapsules,
} from "@/components/work-delegation-capsule";
import { listCollabRequests } from "@/lib/api-digital-employees";
import { listLiveWorkers } from "@/lib/api-live-workers";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api-digital-employees", () => ({
  listCollabRequests: vi.fn(),
}));
vi.mock("@/lib/api-live-workers", () => ({
  listLiveWorkers: vi.fn(async (taskId: string) => ({
    task_id: taskId,
    coordinator_mode: "employee" as const,
    coordinator_session_key: `task:web:${taskId}`,
    workers: [],
  })),
}));

describe("extractDelegationCapsules", () => {
  it("keeps plain assistant replies unchanged", () => {
    const res = extractDelegationCapsules("已检查完服务日志，目前一切正常。");
    expect(res.prose).toBe("已检查完服务日志，目前一切正常。");
    expect(res.capsules).toEqual([]);
  });

  it("extracts trailing 1-line delegation receipt into a delegation capsule", () => {
    const content = [
      "已把这项接口超时排查交给 Core Lead 跟进，有结论或需要拍板时会通知你。",
      "",
      "⚡ 已转交 Core Lead（manager-core）跟进：排查接口超时（协作单 #col-abc123456789）",
    ].join("\n");
    const res = extractDelegationCapsules(content);
    expect(res.prose).toBe("已把这项接口超时排查交给 Core Lead 跟进，有结论或需要拍板时会通知你。");
    expect(res.capsules).toHaveLength(1);
    expect(res.capsules[0]).toMatchObject({
      kind: "delegation",
      targetName: "Core Lead",
      managerId: "manager-core",
      subject: "排查接口超时",
      collabId: "col-abc123456789",
      taskId: null,
    });
  });

  it("extracts enriched delegation receipt with taskId while keeping legacy format compatible", () => {
    const content = [
      "已转交 Core Lead 启动多席位并行排查。",
      "",
      "⚡ 已转交 Core Lead（manager-core）跟进：排查接口超时（协作单 #col-abc123456789 · 任务 #task-live99）",
    ].join("\n");
    const res = extractDelegationCapsules(content);
    expect(res.prose).toBe("已转交 Core Lead 启动多席位并行排查。");
    expect(res.capsules).toHaveLength(1);
    expect(res.capsules[0]).toMatchObject({
      kind: "delegation",
      targetName: "Core Lead",
      managerId: "manager-core",
      subject: "排查接口超时",
      collabId: "col-abc123456789",
      taskId: "task-live99",
    });
  });

  it("extracts trailing multi-line task creation configuration block into a task capsule", () => {
    const content = [
      "已启动后台任务排查这个问题，随时可叫停。",
      "",
      "任务已创建并启动：",
      "- 任务：修复超时问题（task-deadbeef）",
      "- 项目：core-api",
      "- 目录：/srv/core-api",
      "- 工作区：worktree",
    ].join("\n");
    const res = extractDelegationCapsules(content);
    expect(res.prose).toBe("已启动后台任务排查这个问题，随时可叫停。");
    expect(res.capsules).toHaveLength(1);
    expect(res.capsules[0]).toMatchObject({
      kind: "task",
      started: true,
      title: "修复超时问题",
      taskId: "task-deadbeef",
      project: "core-api",
    });
  });
});

describe("WorkDelegationCapsules", () => {
  let host: HTMLDivElement;
  let root: Root;

  async function settle() {
    for (let i = 0; i < 6; i += 1) {
      await act(async () => {
        await Promise.resolve();
      });
    }
  }

  beforeEach(() => {
    vi.clearAllMocks();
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

  it("lazy-loads live collab details only when expanded", async () => {
    vi.mocked(listCollabRequests).mockResolvedValue([
      {
        collab_id: "col-abc123456789",
        from_manager_id: "manager",
        to_manager_id: "manager-core",
        collab_kind: "handoff",
        caller_tier: "manager",
        hop_depth: 0,
        subject: "排查接口超时",
        payload: { task_ids: ["task-9988"] },
        effective_capabilities: ["tasks"],
        state: "accepted",
        response_text: "已启动后台任务 task-9988。",
        created_at: "2026-12-16T00:00:00Z",
        updated_at: "2026-12-16T00:00:05Z",
      },
    ]);

    const extracted = extractDelegationCapsules(
      "已转交处理。\n\n⚡ 已转交 Core Lead（manager-core）跟进：排查接口超时（协作单 #col-abc123456789）",
    );
    await act(async () => {
      root.render(<WorkDelegationCapsules capsules={extracted.capsules} />);
    });
    await settle();

    expect(listCollabRequests).not.toHaveBeenCalled();
    expect(host.textContent).toContain("Core Lead");
    expect(host.textContent).toContain("#col-abc123456789");

    const detailsBtn = host.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
    expect(detailsBtn).not.toBeNull();
    await act(async () => {
      detailsBtn.click();
    });
    await settle();

    expect(listCollabRequests).toHaveBeenCalledWith(
      "manager-core",
      undefined,
      { collab_kind: "handoff", limit: 20 },
    );
    expect(host.textContent).toContain("task-9988");
    const links = Array.from(host.querySelectorAll<HTMLAnchorElement>("a")).map((a) =>
      a.getAttribute("href"),
    );
    expect(links).toContain("#employee?manager=manager-core");
    expect(links).toContain("#work/task/task-9988");
  });

  it("links task capsules to #work/task/<id>", async () => {
    const extracted = extractDelegationCapsules(
      [
        "已启动后台任务排查这个问题。",
        "",
        "任务已创建并启动：",
        "- 任务：修复超时问题（task-deadbeef）",
        "- 项目：core-api",
      ].join("\n"),
    );
    await act(async () => {
      root.render(<WorkDelegationCapsules capsules={extracted.capsules} />);
    });
    await settle();

    const detailsBtn = host.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
    await act(async () => {
      detailsBtn.click();
    });
    await settle();

    const links = Array.from(host.querySelectorAll<HTMLAnchorElement>("a")).map((a) =>
      a.getAttribute("href"),
    );
    expect(links).toContain("#work/task/task-deadbeef");
  });

  it("exposes one-click task jump and lazy-loads live workers only when user expands enriched delegation capsule", async () => {
    vi.mocked(listCollabRequests).mockResolvedValue([]);
    vi.mocked(listLiveWorkers).mockResolvedValue({
      task_id: "task-live99",
      coordinator_mode: "employee",
      coordinator_session_key: "task:web:task-live99",
      workers: [
        {
          dispatch_id: "dsp-1",
          task_id: "task-live99",
          manager_id: "manager-core",
          seat_key: "backend@w1",
          role_kind: "work",
          role_key: "backend",
          role_charter: "",
          title: "Fix timeout",
          state: "working",
          transport_mode: "duplex_chat",
          worktree_mode: "worktree",
          work_dir: "/repo",
          owned_paths: [],
          turn_count: 2,
          cached_input_tokens: 1000,
          total_input_tokens: 2000,
          cache_hit_ratio: 0.5,
          review_mode: "on_demand",
          review_verdict: null,
          last_reviewed_sha: null,
          fast_fix_rounds: 0,
          last_outcome: null,
          last_summary: null,
          files_modified: [],
          keep_open: true,
          idle_expires_at: null,
          created_at: "2026-12-18T04:00:00Z",
          updated_at: "2026-12-18T04:01:00Z",
          ended_at: null,
        },
      ],
    });

    const extracted = extractDelegationCapsules(
      "已转交处理。\n\n⚡ 已转交 Core Lead（manager-core）跟进：排查接口超时（协作单 #col-xyz · 任务 #task-live99）",
    );
    await act(async () => {
      root.render(<WorkDelegationCapsules capsules={extracted.capsules} />);
    });
    await settle();

    // Never calls listLiveWorkers before click.
    expect(listLiveWorkers).not.toHaveBeenCalled();
    const jumpLink = host.querySelector<HTMLAnchorElement>('[data-delegation-open-task="task-live99"]')!;
    expect(jumpLink).not.toBeNull();
    expect(jumpLink.getAttribute("href")).toBe("#work/task/task-live99");

    // Clicking "查看活 Worker" lazily expands and loads workers.
    const liveBtn = host.querySelector<HTMLButtonElement>('[data-delegation-live-workers="task-live99"]')!;
    await act(async () => {
      liveBtn.click();
    });
    await settle();

    expect(listLiveWorkers).toHaveBeenCalledWith("task-live99");
    expect(host.querySelector('[data-delegation-worker-seat="backend@w1"]')).not.toBeNull();
  });

  it("provides actionable Retry buttons on collab and live-worker load errors", async () => {
    vi.mocked(listCollabRequests)
      .mockRejectedValueOnce(new Error("collab offline"))
      .mockResolvedValueOnce([
        {
          collab_id: "col-retry",
          from_manager_id: "manager",
          to_manager_id: "manager-core",
          collab_kind: "handoff",
          caller_tier: "manager",
          hop_depth: 0,
          subject: "排查重试",
          payload: { task_ids: ["task-retry-1"] },
          effective_capabilities: ["tasks"],
          state: "accepted",
          response_text: "已恢复接单。",
          created_at: "2026-12-18T04:00:00Z",
          updated_at: "2026-12-18T04:01:00Z",
        },
      ]);
    vi.mocked(listLiveWorkers)
      .mockRejectedValueOnce(new Error("workers offline"))
      .mockResolvedValueOnce({
        task_id: "task-retry-1",
        coordinator_mode: "employee",
        coordinator_session_key: "task:web:task-retry-1",
        workers: [],
      });

    const extracted = extractDelegationCapsules(
      "已转交。\n\n⚡ 已转交 Core Lead（manager-core）跟进：排查重试（协作单 #col-retry · 任务 #task-retry-1）",
    );
    await act(async () => {
      root.render(<WorkDelegationCapsules capsules={extracted.capsules} />);
    });
    await settle();

    const detailsBtn = host.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
    await act(async () => {
      detailsBtn.click();
    });
    await settle();

    expect(host.querySelector("[data-delegation-error]")).not.toBeNull();
    expect(host.querySelector("[data-delegation-workers-error]")).not.toBeNull();

    // Retry collab load
    const retryCollab = host.querySelector<HTMLButtonElement>("[data-delegation-retry]")!;
    await act(async () => {
      retryCollab.click();
    });
    await settle();
    expect(listCollabRequests).toHaveBeenCalledTimes(2);
    expect(host.querySelector("[data-delegation-error]")).toBeNull();
    expect(host.textContent).toContain("已恢复接单");

    // Retry live workers load
    const retryWorkers = host.querySelector<HTMLButtonElement>("[data-delegation-workers-retry]")!;
    await act(async () => {
      retryWorkers.click();
    });
    await settle();
    expect(listLiveWorkers).toHaveBeenCalledTimes(2);
    expect(host.querySelector("[data-delegation-workers-error]")).toBeNull();
  });
});
