// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  WorkDelegationCapsules,
  extractDelegationCapsules,
} from "@/components/work-delegation-capsule";
import { listCollabRequests } from "@/lib/api-digital-employees";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api-digital-employees", () => ({
  listCollabRequests: vi.fn(),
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
});
