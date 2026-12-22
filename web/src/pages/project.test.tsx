// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectPage } from "@/pages/project";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";
import { fetchTasks, type Project, type TaskInfo } from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchTasks: vi.fn(),
  // The other overview cards stay loading; only the tasks card is under test.
  fetchKnowledge: vi.fn(() => new Promise(() => {})),
  fetchProjectAgentSettings: vi.fn(() => new Promise(() => {})),
  fetchProjectInstalls: vi.fn(() => new Promise(() => {})),
}));
vi.mock("@/lib/use-projects", () => ({
  useProjects: () => ({
    projects: [{ project_id: "demo", name: "Demo", work_dir: "", task_count: 2, active_count: 0, roles: [] } as unknown as Project],
    projectsRoot: "", error: "", reload: async () => {},
  }),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("project overview task preview", () => {
  let container: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("asks for tasks without the ones schedules created", async () => {
    const real = { task_id: "real", name: "Real work", status: "completed" } as TaskInfo;
    vi.mocked(fetchTasks).mockResolvedValue({ tasks: [real], next_before: null, counts: { completed: 1 }, hidden_scheduled: 206 });
    await act(async () => root.render(<ProjectPage sub="demo" onNavigate={() => {}} />));
    expect(fetchTasks).toHaveBeenCalledWith({ projectId: "demo", limit: 5, excludeScheduled: true });
    expect(container.textContent).toContain("Real work");
  });

  it("says so when only scheduled tasks exist", async () => {
    vi.mocked(fetchTasks).mockResolvedValue({ tasks: [], next_before: null, counts: {}, hidden_scheduled: 4 });
    await act(async () => root.render(<ProjectPage sub="demo" onNavigate={() => {}} />));
    expect(container.textContent).toContain("Only tasks from schedules so far");
  });

  it("renders ProjectPage in Chinese when looper.locale is zh and switches to en", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    const stopped = { task_id: "t-stop", project_id: "demo", name: "Stopped job", status: "stopped" } as TaskInfo;
    vi.mocked(fetchTasks).mockResolvedValue({ tasks: [stopped], next_before: null, counts: { stopped: 1 }, hidden_scheduled: 0 });
    await act(async () => root.render(<ProjectPage sub="demo" onNavigate={() => {}} />));

    const zhText = container.textContent ?? "";
    expect(zhText).toContain("概览");
    expect(zhText).toContain("知识库");
    expect(zhText).toContain("技能");
    expect(zhText).toContain("智能体配置");
    expect(zhText).toContain("角色模板");
    expect(zhText).toContain("定时调度");
    expect(zhText).toContain("项目设置");
    expect(zhText).toContain("未设置默认工作目录");
    expect(zhText).toContain("已停止");
    expect(zhText).toContain("归档");
    expect(zhText).toContain("已归档");

    await act(async () => {
      applyLocale("en");
    });
    const enText = container.textContent ?? "";
    expect(enText).toContain("Overview");
    expect(enText).toContain("Knowledge");
    expect(enText).toContain("Skills");
    expect(enText).toContain("Schedules");
    expect(enText).toContain("Settings");
    expect(enText).toContain("No default directory");
    expect(enText).toContain("Archive");
    expect(enText).toContain("Archived");
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("archives a stopped task with 404 fallback to done and restores from archived list", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    const stopped = { task_id: "t-stop", project_id: "demo", name: "Paused work", status: "stopped" } as TaskInfo;
    vi.mocked(fetchTasks).mockResolvedValue({ tasks: [stopped], next_before: null, counts: { stopped: 1 }, hidden_scheduled: 0 });

    const calls: { url: string; body: unknown }[] = [];
    const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : null;
      calls.push({ url, body });
      if (url === "/api/v1/tasks/archive") {
        return new Response(JSON.stringify({ status: "error", error: { code: "not_found", message: "Not found" } }), { status: 404 });
      }
      if (url === "/api/v1/tasks/done" || url === "/api/v1/tasks/unarchive") {
        return Response.json({ status: "ok", result: { ok: true } });
      }
      if (url === "/api/v1/tasks/archived_list") {
        return Response.json({ status: "ok", result: { tasks: [stopped] } });
      }
      return Response.json({ status: "ok", result: {} });
    });
    vi.stubGlobal("fetch", fetcher);

    await act(async () => root.render(<ProjectPage sub="demo" onNavigate={() => {}} />));
    calls.length = 0;
    const archiveBtn = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "归档");
    expect(archiveBtn).toBeDefined();
    await act(async () => archiveBtn!.click());

    expect(calls.map((c) => c.url)).toEqual(["/api/v1/tasks/archive", "/api/v1/tasks/done"]);
    expect(calls[0].body).toEqual({ task_id: "t-stop" });
    expect(container.textContent).not.toContain("Paused work");

    const archivedToggle = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes("已归档"));
    expect(archivedToggle).toBeDefined();
    await act(async () => archivedToggle!.click());
    expect(container.textContent).toContain("Paused work");

    const restoreBtn = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "恢复");
    expect(restoreBtn).toBeDefined();
    await act(async () => restoreBtn!.click());
    expect(calls.some((c) => c.url === "/api/v1/tasks/unarchive")).toBe(true);
    expect(container.textContent).toContain("暂无已归档任务");

    vi.unstubAllGlobals();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("mounts collapsible Workspace Files section lazily and loads project files when expanded", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    vi.mocked(fetchTasks).mockResolvedValue({ tasks: [], next_before: null, counts: {}, hidden_scheduled: 0 });
    const urls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      urls.push(url);
      if (url.endsWith("/api/v1/projects/files_list")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "demo",
            kind: "ok",
            truncated: false,
            reason: null,
            entries: [{ path: "README.md", kind: "file", size: 12 }],
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => root.render(<ProjectPage sub="demo" onNavigate={() => {}} />));
    const toggle = container.querySelector<HTMLButtonElement>("[data-project-files-toggle]");
    expect(toggle).not.toBeNull();
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(urls.some((u) => u.includes("/projects/files_list"))).toBe(false);

    await act(async () => { toggle!.click(); });
    await act(async () => { await Promise.resolve(); });
    expect(toggle?.getAttribute("aria-expanded")).toBe("true");
    expect(urls.some((u) => u.includes("/projects/files_list"))).toBe(true);
    expect(container.textContent).toContain("README.md");

    vi.unstubAllGlobals();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });
});
