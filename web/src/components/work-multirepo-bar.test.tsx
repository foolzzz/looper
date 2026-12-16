// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectWorkspaceGroupCard } from "@/components/project-workspace-group-card";
import { WorkGitPrPanel } from "@/components/work-git-pr-panel";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 10; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

function stubWorkGitPanelBase(overrides: (url: string, body: Record<string, unknown>) => Response | null) {
  const calls: { url: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    calls.push({ url, body });
    const custom = overrides(url, body);
    if (custom) return custom;

    if (url.includes("/tasks/git_status")) {
      return Response.json({
        status: "ok",
        result: {
          task_id: "t-multi",
          kind: "ok",
          branch: "codex/t-multi",
          base_branch: "main",
          ahead: 1,
          behind: 0,
          files: [],
          commits: [],
          reason: null,
        },
      });
    }
    if (url.includes("/tasks/pr_status")) {
      return Response.json({
        status: "ok",
        result: {
          task_id: "t-multi",
          kind: "no_pr",
          pr: null,
          checks: [],
          review_comments: [],
          reason: "no_pr_for_branch",
        },
      });
    }
    return Response.json({ status: "ok", result: {} });
  }));
  return calls;
}

describe("WorkMultiRepoBar", () => {
  it("renders nothing intrusive when project has no companion repositories", async () => {
    stubWorkGitPanelBase((url) => {
      if (url.includes("/workspace_groups/get")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "p-1",
            primary_work_dir: "/repo/primary",
            companion_repos: [],
            worktree_base: null,
          },
        });
      }
      return null;
    });

    await act(async () => {
      root.render(<WorkGitPrPanel taskId="t-multi" projectId="p-1" />);
    });
    await settle();

    expect(host.querySelector("[data-multirepo-bar]")).toBeNull();
  });

  it("switches between primary and companion repos, provisions aligned worktrees, handles dirty cleanup refusal, and supports EN/ZH + dismissible banners", async () => {
    let provisioned = false;

    const calls = stubWorkGitPanelBase((url, body) => {
      if (url.includes("/workspace_groups/get")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "p-1",
            primary_work_dir: "/repos/primary",
            companion_repos: [
              { alias: "api", path: "/repos/api", default_branch: "main", role: "backend" },
            ],
            worktree_base: "/repos/worktrees",
          },
        });
      }
      if (url.includes("/workspace_groups/aggregate_status")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "p-1",
            task_slug: "t-multi",
            worktree_base: "/repos/worktrees",
            branch_aligned: provisioned,
            dirty_repos: 1,
            total_repos: 2,
            provisioned_count: provisioned ? 2 : 0,
            repos: [
              {
                alias: "primary",
                role: "primary",
                is_primary: true,
                repo_path: "/repos/primary",
                active_path: provisioned ? "/repos/worktrees/t-multi/primary" : "/repos/primary",
                worktree_path: provisioned ? "/repos/worktrees/t-multi/primary" : null,
                worktree_active: provisioned,
                ok: true,
                error: null,
                branch: provisioned ? "codex/t-multi" : "main",
                default_branch: "main",
                staged_count: 0,
                unstaged_count: 0,
                untracked_count: 0,
                dirty_count: 0,
                clean: true,
                ahead: 1,
                behind: 0,
                diff_summary: "",
                files: [],
              },
              {
                alias: "api",
                role: "backend",
                is_primary: false,
                repo_path: "/repos/api",
                active_path: provisioned ? "/repos/worktrees/t-multi/api" : "/repos/api",
                worktree_path: provisioned ? "/repos/worktrees/t-multi/api" : null,
                worktree_active: provisioned,
                ok: true,
                error: null,
                branch: provisioned ? "codex/t-multi" : "develop",
                default_branch: "main",
                staged_count: 1,
                unstaged_count: 1,
                untracked_count: 0,
                dirty_count: 1,
                clean: false,
                ahead: 0,
                behind: 0,
                diff_summary: "1 file changed, 12 insertions(+)",
                files: [{ path: "src/handler.go", status: "modified", staged: true }],
              },
            ],
          },
        });
      }
      if (url.includes("/workspace_groups/provision_task_worktrees")) {
        provisioned = true;
        return Response.json({
          status: "ok",
          result: {
            ok: true,
            project_id: "p-1",
            task_slug: "t-multi",
            branch: "codex/t-multi",
            worktree_base: "/repos/worktrees",
            worktrees: [
              {
                alias: "primary",
                repo_path: "/repos/primary",
                worktree_path: "/repos/worktrees/t-multi/primary",
                branch: "codex/t-multi",
                default_branch: "main",
                role: "primary",
                created_branch: true,
              },
              {
                alias: "api",
                repo_path: "/repos/api",
                worktree_path: "/repos/worktrees/t-multi/api",
                branch: "codex/t-multi",
                default_branch: "main",
                role: "backend",
                created_branch: true,
              },
            ],
            failed_alias: null,
            error: null,
            rolled_back: [],
            rollback_errors: [],
          },
        });
      }
      if (url.includes("/workspace_groups/cleanup_task_worktrees")) {
        if (!body.force) {
          return Response.json({
            status: "ok",
            result: {
              ok: false,
              project_id: "p-1",
              task_slug: "t-multi",
              worktree_base: "/repos/worktrees",
              force: false,
              results: [
                { alias: "primary", worktree_path: "/repos/worktrees/t-multi/primary", status: "removed", dirty_count: 0, branch_deleted: false, error: null },
                { alias: "api", worktree_path: "/repos/worktrees/t-multi/api", status: "refused_dirty", dirty_count: 1, branch_deleted: false, error: "dirty" },
              ],
            },
          });
        }
        provisioned = false;
        return Response.json({
          status: "ok",
          result: {
            ok: true,
            project_id: "p-1",
            task_slug: "t-multi",
            worktree_base: "/repos/worktrees",
            force: true,
            results: [
              { alias: "primary", worktree_path: "/repos/worktrees/t-multi/primary", status: "not_found", dirty_count: 0, branch_deleted: false, error: null },
              { alias: "api", worktree_path: "/repos/worktrees/t-multi/api", status: "removed", dirty_count: 1, branch_deleted: false, error: null },
            ],
          },
        });
      }
      return null;
    });

    await act(async () => {
      root.render(<WorkGitPrPanel taskId="t-multi" projectId="p-1" />);
    });
    await settle();

    // Bar renders with diverged badge initially.
    expect(host.querySelector("[data-multirepo-bar]")).not.toBeNull();
    expect(host.textContent).toContain("分支未对齐");
    expect(host.querySelector('[data-repo-pill="api"]')).not.toBeNull();

    // Switch to companion repo `api`.
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-repo-pill="api"]')!.click();
    });
    await settle();
    expect(host.querySelector('[data-companion-inspector="api"]')).not.toBeNull();
    expect(host.textContent).toContain("src/handler.go");
    expect(host.textContent).toContain("1 file changed, 12 insertions(+)");

    // Return to primary repo.
    const backBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("返回主仓"))!;
    await act(async () => {
      backBtn.click();
    });
    await settle();
    expect(host.querySelector('[data-companion-inspector="api"]')).toBeNull();

    // Provision aligned worktrees via confirmation UI.
    const provToggle = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("建齐 Worktree"))!;
    await act(async () => { provToggle.click(); });
    const confirmProv = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("确认创建"))!;
    await act(async () => { confirmProv.click(); });
    await settle();

    expect(calls.some((c) => c.url.includes("/workspace_groups/provision_task_worktrees"))).toBe(true);
    expect(host.textContent).toContain("分支已对齐");
    expect(host.textContent).toContain("已为 2 个仓库创建对齐 Worktree");

    // Dismiss the success banner via X button.
    const dismissBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭提示"]')!;
    await act(async () => { dismissBtn.click(); });
    expect(host.textContent).not.toContain("已为 2 个仓库创建对齐 Worktree");

    // Trigger cleanup -> dirty refusal -> clicking "强制清理…" MUST route to explicit destructive confirmation (not fire force=true directly).
    const cleanToggle = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "清理")!;
    await act(async () => { cleanToggle.click(); });
    const confirmClean = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("确认清理"))!;
    await act(async () => { confirmClean.click(); });
    await settle();

    expect(host.textContent).toContain("以下仓库存在未提交改动");
    const forceShortcut = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("强制清理…"))!;
    await act(async () => { forceShortcut.click(); });
    await settle();

    // Must NOT have called force: true yet!
    expect(calls.some((c) => c.url.includes("/workspace_groups/cleanup_task_worktrees") && c.body.force === true)).toBe(false);
    expect(host.textContent).toContain("永久丢弃");
    const confirmForceBtn = [...host.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("确认强制清理（将永久丢弃未提交改动）"),
    )!;
    expect(confirmForceBtn).toBeDefined();

    await act(async () => { confirmForceBtn.click(); });
    await settle();

    const forceCall = calls.find((c) => c.url.includes("/workspace_groups/cleanup_task_worktrees") && c.body.force === true);
    expect(forceCall).toBeDefined();

    // Switch locale to EN.
    act(() => { applyLocale("en"); });
    await settle();
    expect(host.textContent).toContain("Multi-Repo");
    expect(host.textContent).toContain("Provision Aligned Worktrees");
  });

  it("resets stale state across taskId switches, localizes detached HEAD & truncates long branches, and surfaces rollback_errors", async () => {
    stubWorkGitPanelBase((url, body) => {
      if (url.includes("/workspace_groups/get")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "p-1",
            primary_work_dir: "/repos/primary",
            companion_repos: [
              { alias: "api", path: "/repos/api", default_branch: "main", role: "backend" },
            ],
            worktree_base: "/repos/worktrees",
          },
        });
      }
      if (url.includes("/workspace_groups/aggregate_status")) {
        const isSecondTask = body.task_id === "t-second";
        return Response.json({
          status: "ok",
          result: {
            project_id: "p-1",
            task_slug: String(body.task_id ?? "t-first"),
            worktree_base: "/repos/worktrees",
            branch_aligned: false,
            dirty_repos: 0,
            total_repos: 2,
            provisioned_count: 0,
            repos: [
              {
                alias: "primary",
                role: "primary",
                is_primary: true,
                repo_path: "/repos/primary",
                active_path: "/repos/primary",
                worktree_path: null,
                worktree_active: false,
                ok: true,
                error: null,
                branch: isSecondTask ? "codex/second-task" : "codex/very-long-feature-branch-name-that-should-truncate-cleanly",
                default_branch: "main",
                staged_count: 0,
                unstaged_count: 0,
                untracked_count: 0,
                dirty_count: 0,
                clean: true,
                ahead: 0,
                behind: 0,
                diff_summary: "",
                files: [],
              },
              {
                alias: "api",
                role: "backend",
                is_primary: false,
                repo_path: "/repos/api",
                active_path: "/repos/api",
                worktree_path: null,
                worktree_active: false,
                ok: true,
                error: null,
                branch: null,
                default_branch: "main",
                staged_count: 0,
                unstaged_count: 0,
                untracked_count: 0,
                dirty_count: 0,
                clean: true,
                ahead: 0,
                behind: 0,
                diff_summary: "",
                files: [],
              },
            ],
          },
        });
      }
      if (url.includes("/workspace_groups/provision_task_worktrees")) {
        return Response.json({
          status: "ok",
          result: {
            ok: false,
            project_id: "p-1",
            task_slug: "t-first",
            branch: "codex/t-first",
            worktree_base: "/repos/worktrees",
            worktrees: [],
            failed_alias: "api",
            error: "base branch missing",
            rolled_back: ["primary"],
            rollback_errors: ["primary: branch lock held"],
          },
        });
      }
      return null;
    });

    await act(async () => {
      root.render(<WorkGitPrPanel taskId="t-first" projectId="p-1" />);
    });
    await settle();

    // Detached HEAD is localized in ZH and long branch has truncate + title.
    expect(host.textContent).toContain("游离 HEAD");
    const longBranchEl = host.querySelector('[title="codex/very-long-feature-branch-name-that-should-truncate-cleanly"]');
    expect(longBranchEl).not.toBeNull();
    expect(longBranchEl?.className).toContain("truncate");

    // Trigger provision failure with rollback_errors surfaced explicitly.
    const provToggle = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("建齐 Worktree"))!;
    await act(async () => { provToggle.click(); });
    const confirmProv = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("确认创建"))!;
    await act(async () => { confirmProv.click(); });
    await settle();

    expect(host.textContent).toContain("base branch missing");
    expect(host.textContent).toContain("已原子回滚：primary");
    expect(host.textContent).toContain("回滚异常：primary: branch lock held");

    // Switch taskId -> stale error banner & confirm panel must be cleared.
    await act(async () => {
      root.render(<WorkGitPrPanel taskId="t-second" projectId="p-1" />);
    });
    await settle();

    expect(host.textContent).not.toContain("base branch missing");
    expect(host.textContent).not.toContain("回滚异常");
    expect(host.textContent).toContain("codex/second-task");
  });
});

describe("ProjectWorkspaceGroupCard", () => {
  it("loads, adds, saves companion repositories, and supports bilingual UI", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, body });
      if (url.includes("/workspace_groups/get")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "proj-demo",
            primary_work_dir: "/repos/main-app",
            companion_repos: [],
            worktree_base: null,
          },
        });
      }
      if (url.includes("/workspace_groups/set")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "proj-demo",
            primary_work_dir: "/repos/main-app",
            companion_repos: [
              { alias: "sdk", path: "/repos/sdk", default_branch: "main", role: "sdk" },
            ],
            worktree_base: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(<ProjectWorkspaceGroupCard projectId="proj-demo" primaryWorkDir="/repos/main-app" />);
    });
    await settle();

    const addBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("添加伴随仓库"))!;
    await act(async () => { addBtn.click(); });

    const inputs = host.querySelectorAll<HTMLInputElement>("input");
    // inputs[0] is worktree_base, inputs[1..4] are alias, path, default_branch, role
    const setVal = (el: HTMLInputElement, val: string) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(el, val);
      el.dispatchEvent(new Event("input", { bubbles: true }));
    };
    await act(async () => {
      setVal(inputs[1], "sdk");
      setVal(inputs[2], "/repos/sdk");
      setVal(inputs[3], "main");
      setVal(inputs[4], "sdk");
    });

    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("保存多仓配置"))!;
    await act(async () => { saveBtn.click(); });
    await settle();

    const setCall = calls.find((c) => c.url.includes("/workspace_groups/set"));
    expect(setCall?.body).toEqual({
      project_id: "proj-demo",
      companion_repos: [{ alias: "sdk", path: "/repos/sdk", default_branch: "main", role: "sdk" }],
      worktree_base: null,
    });
    expect(host.textContent).toContain("已保存多仓工作区配置");

    act(() => { applyLocale("en"); });
    await settle();
    expect(host.textContent).toContain("Companion Repositories / Workspace Group");
    expect(host.textContent).toContain("Add Companion Repo");
  });

  it("keeps unloaded retry placeholder when loadError is dismissed instead of showing a fake empty form", async () => {
    let shouldFail = true;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/workspace_groups/get")) {
        if (shouldFail) {
          return new Response(
            JSON.stringify({ status: "error", error: { code: "unavailable", message: "backend offline" } }),
            { status: 503 },
          );
        }
        return Response.json({
          status: "ok",
          result: {
            project_id: "proj-demo",
            primary_work_dir: "/repos/main-app",
            companion_repos: [],
            worktree_base: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(<ProjectWorkspaceGroupCard projectId="proj-demo" primaryWorkDir="/repos/main-app" />);
    });
    await settle();

    expect(host.textContent).toContain("backend offline");
    expect(host.querySelector("[data-workspace-group-unloaded]")).not.toBeNull();
    expect(host.textContent).not.toContain("保存多仓配置");

    // Dismiss error banner -> must STILL show unloaded placeholder with Retry, NOT the editable form.
    const dismissBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭错误"]')!;
    await act(async () => { dismissBtn.click(); });
    expect(host.textContent).not.toContain("backend offline");
    expect(host.querySelector("[data-workspace-group-unloaded]")).not.toBeNull();
    expect(host.textContent).toContain("暂未加载多仓配置，请重试。");
    expect(host.textContent).not.toContain("保存多仓配置");

    // Retry succeeds -> form now renders.
    shouldFail = false;
    const retryBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "重试")!;
    await act(async () => { retryBtn.click(); });
    await settle();

    expect(host.querySelector("[data-workspace-group-unloaded]")).toBeNull();
    expect(host.textContent).toContain("保存多仓配置");
  });
});
