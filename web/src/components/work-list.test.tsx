// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkList } from "@/components/work-list";
import { WorkPage } from "@/pages/work";
import { useProjects } from "@/lib/use-projects";
import { FIND_UNAVAILABLE, type WorkTask } from "@/lib/work";

vi.mock("@/lib/use-projects", () => ({ useProjects: vi.fn() }));
vi.mock("@/components/project-dialog", () => ({
  ProjectDialog: ({
    onClose,
    onCreated,
  }: {
    onClose: () => void;
    onCreated: (project: { project_id: string; name: string }) => void;
  }) => (
    <div role="dialog" aria-label="New project">
      <button type="button" onClick={() => onCreated({ project_id: "p-created", name: "Created" })}>Create</button>
      <button type="button" onClick={onClose}>Close</button>
    </div>
  ),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

interface Answer { status: number; body: unknown }
type Handler = (url: string, method: string, body: Record<string, unknown>) => Answer;

const calls: { url: string; body: Record<string, unknown> }[] = [];
let handler: Handler = () => ({ status: 200, body: { status: "ok", result: {} } });
let host: HTMLDivElement;
let root: Root;

function task(partial: Partial<WorkTask> & Pick<WorkTask, "task_id">): WorkTask {
  return {
    title: partial.task_id, project_id: "p-beta", project_name: "Beta", status: "completed", group: "completed",
    last_activity_at: "2026-11-24T00:00:00Z", last_seq: 1, waiting_gates: 0, needs_you: false, unseen: false, ...partial,
  };
}

const OPEN: WorkTask[] = [
  task({ task_id: "t-b1", title: "Beta new", status: "running", group: "in_progress", unseen: true, last_seq: 7 }),
  task({
    task_id: "t-a1", title: "Alpha wait", project_id: "p-alpha", project_name: "Alpha",
    status: "waiting_user", group: "needs_you", needs_you: true, waiting_gates: 2, gate_question: "Which database?",
  }),
  task({ task_id: "t-b2", title: "", status: "init", group: "ready" }),
  task({ task_id: "t-exec", title: "Still running", status: "executing", group: "in_progress", waiting_gates: 1, needs_you: false, gate_question: "Ship this build?" }),
  task({ task_id: "t-budget", title: "Approve spend", status: "awaiting_budget", group: "needs_you", needs_you: false, gate_question: null }),
  task({ task_id: "t-wait", title: "Quiet wait", status: "waiting", group: "in_progress", needs_you: false, project_id: "p-gamma", project_name: "Gamma" }),
  task({ task_id: "t-pend", title: "In queue", status: "pending", group: "ready", needs_you: false, project_id: "p-gamma", project_name: "Gamma" }),
];

const OPEN_COUNTS = { running: 1, init: 1, waiting_user: 1, executing: 1, awaiting_budget: 1, waiting: 4, pending: 1 };

const ENDED: Record<string, { items: WorkTask[]; next_cursor: string | null }> = {
  "": { items: [task({ task_id: "e1" }), task({ task_id: "e2" })], next_cursor: "c1" },
  c1: { items: [task({ task_id: "e3" }), task({ task_id: "e4" })], next_cursor: "c2" },
  c2: { items: [task({ task_id: "e5" })], next_cursor: null },
};

function hoursAgo(hours: number): string {
  return new Date(Date.now() - hours * 60 * 60 * 1000).toISOString();
}

function daysAgo(days: number): string {
  return new Date(Date.now() - days * 24 * 60 * 60 * 1000).toISOString();
}

const PROJECT_TASKS_PAGE_1 = [
  {
    task_id: "pt-done",
    name: "Done older",
    requirement: "Done older",
    goal_id: "g-done",
    status: "completed",
    group: "completed",
    phase: "done",
    planner_id: null,
    correlation_id: "c-1",
    created_at: hoursAgo(1),
    updated_at: hoursAgo(1),
    completed_at: hoursAgo(1),
    project_id: "p-beta",
    project_name: "Beta",
    work_dir: "/repo/beta",
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
  },
  {
    task_id: "pt-run",
    name: "Running feature",
    requirement: "Running feature",
    goal_id: "g-run",
    status: "running",
    group: "in_progress",
    phase: "executing",
    planner_id: null,
    correlation_id: "c-2",
    created_at: hoursAgo(2),
    updated_at: hoursAgo(2),
    completed_at: null,
    project_id: "p-beta",
    project_name: "Beta",
    work_dir: "/repo/beta",
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
  },
  {
    task_id: "pt-wait",
    name: "Waiting gate",
    requirement: "Waiting gate",
    goal_id: "g-wait",
    status: "waiting_user",
    group: "needs_you",
    phase: "gate",
    planner_id: null,
    correlation_id: "c-3",
    created_at: hoursAgo(3),
    updated_at: hoursAgo(3),
    completed_at: null,
    project_id: "p-beta",
    project_name: "Beta",
    work_dir: "/repo/beta",
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
  },
];

const PROJECT_TASKS_PAGE_2 = [
  {
    task_id: "pt-more",
    name: "Older task page 2",
    requirement: "Older task page 2",
    goal_id: "g-more",
    status: "completed",
    group: "completed",
    phase: "done",
    planner_id: null,
    correlation_id: "c-4",
    created_at: hoursAgo(12),
    updated_at: hoursAgo(12),
    completed_at: hoursAgo(12),
    project_id: "p-beta",
    project_name: "Beta",
    work_dir: "/repo/beta",
    schedule_id: null,
    schedule_name: null,
    continues_schedule_session: false,
  },
];

let missingList = false;
let missingSelect = false;
let openCursor: string | null = null;
let openItems: WorkTask[] = OPEN;
let withTotals = true;
let projectTasksHasMore = false;
let gateRows: {
  task: { task_id: string; name: string; status: string; group: string; project_id: string; project_name: string };
  gate: { step_id: string; step: string; state: string };
  agenda_open: number;
  last_message: null;
}[] = [];

function answer(url: string, method: string, body: Record<string, unknown>): Answer {
  if (method === "GET" && url.includes("/select") && missingSelect) {
    return { status: 404, body: { status: "error", error: { code: "not_found", message: `no GET ${url}` } } };
  }
  if (method === "GET") return { status: 405, body: { status: "error", error: { code: "invalid", message: "use POST" } } };
  if (url.includes("manager_sessions/create")) {
    return { status: 200, body: { status: "ok", result: { session_id: "op-new-session", name: body.name, state: "active" } } };
  }
  if (url.includes("gates/list")) {
    return {
      status: 200,
      body: {
        status: "ok",
        result: {
          gates: gateRows,
          total: gateRows.length,
          limit: 15,
          offset: 0,
          next_cursor: null,
          has_more: false,
          counts: { open: gateRows.length, waiting_user: gateRows.length, waiting_planner: 0, closed: 0, all: gateRows.length },
        },
      },
    };
  }
  if (url.includes("tasks/done")) {
    return { status: 200, body: { status: "ok", result: { task_id: body.task_id, status: "completed", changed: true, warning: null } } };
  }
  if (url.includes("tasks/delete")) {
    return { status: 200, body: { status: "ok", result: { deleted: true } } };
  }
  if (url.includes("tasks/page")) {
    if (body.before === "cursor-p2") {
      return {
        status: 200,
        body: { status: "ok", result: { tasks: PROJECT_TASKS_PAGE_2, next_before: null, counts: {}, hidden_scheduled: 0 } },
      };
    }
    return {
      status: 200,
      body: {
        status: "ok",
        result: {
          tasks: PROJECT_TASKS_PAGE_1,
          next_before: projectTasksHasMore ? "cursor-p2" : null,
          counts: {},
          hidden_scheduled: 0,
        },
      },
    };
  }
  if (url.includes("tasks/work_list")) {
    if (missingList) return { status: 404, body: { status: "error", error: { code: "not_found", message: `no POST ${url}` } } };
    if (body.section === "open") {
      return {
        status: 200,
        body: {
          status: "ok",
          result: {
            items: openItems,
            next_cursor: openCursor,
            counts: openItems.length ? OPEN_COUNTS : {},
            ...(withTotals && openItems.length ? { needs_you_total: 4 } : {}),
          },
        },
      };
    }
    const page = ENDED[String(body.cursor ?? "")] ?? ENDED[""];
    return { status: 200, body: { status: "ok", result: page } };
  }
  return { status: 200, body: { status: "ok", result: {} } };
}

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}
function button(rootNode: ParentNode, name: string): HTMLButtonElement {
  const buttons = [...rootNode.querySelectorAll("button")];
  const found = buttons.find((item) => item.textContent?.trim() === name)
    ?? buttons.find((item) => item.textContent?.includes(name));
  if (!found) throw new Error(`no button ${name}`);
  return found as HTMLButtonElement;
}
async function click(el: Element) {
  await act(async () => { el.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  await settle();
}
async function show(extra: Partial<Parameters<typeof WorkList>[0]> = {}) {
  await act(async () => {
    root.render(
      <WorkList
        selection={{ kind: "manager" }}
        preferredProjectId={null}
        onOpenTask={vi.fn()}
        onOpenManager={vi.fn()}
        onSelectSession={vi.fn()}
        onOpenProject={vi.fn()}
        onFinder={vi.fn()}
        onFind={vi.fn()}
        {...extra}
      />,
    );
  });
  await settle();
}

beforeEach(() => {
  calls.length = 0;
  missingList = false;
  missingSelect = false;
  openCursor = null;
  openItems = OPEN;
  withTotals = true;
  projectTasksHasMore = false;
  gateRows = [];
  handler = answer;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
    calls.push({ url: String(url), body });
    const next = handler(String(url), method, body);
    return new Response(JSON.stringify(next.body), { status: next.status, headers: { "Content-Type": "application/json" } });
  }));
  vi.mocked(useProjects).mockReturnValue({
    projects: [{ project_id: "p-beta", name: "Beta", work_dir: "/repo/beta", task_count: 3, active_count: 1 } as never],
    projectsRoot: "",
    error: "",
    reload: vi.fn(),
  });
  window.localStorage.clear();
  window.sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

describe("Work list V3", () => {
  it("omits 新建任务 button, shows unified 数字员工 sessions, Projects, Active, and collapsed Recent Completed", async () => {
    await show();
    expect(host.textContent).not.toContain("新建任务");
    expect(host.textContent).not.toContain("管家");

    const sessionsSection = host.querySelector('section[data-work-section="sessions"]')!;
    const projectsSection = host.querySelector('section[data-work-section="projects"]')!;
    const activeSection = host.querySelector('section[data-work-section="active"]')!;
    const endedSection = host.querySelector('section[data-work-section="ended"]')!;

    expect(sessionsSection.getAttribute("data-open")).toBe("true");
    expect(projectsSection.getAttribute("data-open")).toBe("true");
    expect(activeSection.getAttribute("data-open")).toBe("true");
    expect(endedSection.getAttribute("data-open")).toBe("false");

    // Recent completed filters are not rendered while collapsed.
    expect(endedSection.querySelector("select")).toBeNull();

    // Primary link defaults to 前台秘书.
    const managerLink = sessionsSection.querySelector<HTMLAnchorElement>('a[href="#work/manager"]')!;
    expect(managerLink.textContent?.trim()).toBe("前台秘书");

    // Header actions are icon-only.
    expect(sessionsSection.querySelector('button[aria-label="新建会话"]')).not.toBeNull();
    expect(sessionsSection.querySelector('button[aria-label="查找会话或任务"]')).not.toBeNull();
    expect(projectsSection.querySelector('button[aria-label="新建项目"]')).not.toBeNull();
  });

  it("presses N outside editable inputs to create a new session (not a draft)", async () => {
    const onSelectSession = vi.fn();
    await show({ onSelectSession });
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "n", bubbles: true, cancelable: true }));
    });
    await settle();
    expect(calls.some((c) => c.url.includes("manager_sessions/create"))).toBe(true);
    expect(calls.some((c) => c.url.includes("create_draft"))).toBe(false);
    expect(onSelectSession).toHaveBeenCalledWith("manager", "op-new-session");
  });

  it("renders Projects inside Work left pane, expands project task tree on click, and portals New project dialog to document.body", async () => {
    const onOpenProject = vi.fn();
    const onOpenTask = vi.fn();
    projectTasksHasMore = true;
    await show({ onOpenProject, onOpenTask });
    const projectsSection = host.querySelector('section[data-work-section="projects"]')!;
    const projLink = projectsSection.querySelector<HTMLAnchorElement>('a[href="#work/project/p-beta"]')!;
    expect(projLink.textContent).toContain("Beta");
    // Tree is lazy: no tasks/page fetch before expanding.
    expect(calls.some((c) => c.url.includes("tasks/page"))).toBe(false);

    await click(projLink);
    expect(onOpenProject).toHaveBeenCalledWith("p-beta");
    expect(calls.some((c) => c.url.includes("tasks/page") && c.body.project_id === "p-beta")).toBe(true);

    const group = projectsSection.querySelector('[role="group"][aria-label="Beta 的任务"]')!;
    expect(group).not.toBeNull();
    // Sorted by strict priority: in progress (running) before waiting (waiting_user) before completed.
    const childLinks = [...group.querySelectorAll<HTMLAnchorElement>("a")];
    expect(childLinks.map((a) => a.getAttribute("href"))).toEqual([
      "#work/task/pt-run",
      "#work/task/pt-wait",
      "#work/task/pt-done",
    ]);

    // In-tree Load More fetches next_before page and appends cleanly.
    await click(button(group, "加载更多"));
    expect([...group.querySelectorAll<HTMLAnchorElement>("a")].map((a) => a.getAttribute("href"))).toContain("#work/task/pt-more");

    // Clicking a child task opens it in-place inside Work.
    await click(group.querySelector<HTMLAnchorElement>('a[href="#work/task/pt-run"]')!);
    expect(onOpenTask).toHaveBeenCalledWith("pt-run");

    // Creating a new project via ProjectDialog expands and opens it inside Work.
    await click(projectsSection.querySelector('button[aria-label="新建项目"]')!);
    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.parentElement).toBe(document.body);
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    await click(button(dialog, "Create"));
    expect(onOpenProject).toHaveBeenCalledWith("p-created");
    expect(JSON.parse(window.localStorage.getItem("looper.work.expandedProjects") ?? "[]")).toContain("p-created");
  });

  it("toggles project tree independently via chevron, persists in localStorage, and toggles active project on re-click", async () => {
    const onOpenProject = vi.fn();
    await show({ onOpenProject });
    const projectsSection = host.querySelector('section[data-work-section="projects"]')!;
    const chevron = projectsSection.querySelector<HTMLButtonElement>('button[aria-label="展开项目任务"]')!;
    expect(chevron.getAttribute("aria-expanded")).toBe("false");

    await click(chevron);
    expect(onOpenProject).not.toHaveBeenCalled();
    expect(projectsSection.querySelector('button[aria-label="收起项目任务"]')?.getAttribute("aria-expanded")).toBe("true");
    expect(projectsSection.querySelector('[role="group"][aria-label="Beta 的任务"]')).not.toBeNull();
    expect(JSON.parse(window.localStorage.getItem("looper.work.expandedProjects") ?? "[]")).toEqual(["p-beta"]);

    // Persisted across remount.
    act(() => root.unmount());
    root = createRoot(host);
    await show({ selection: { kind: "project", projectId: "p-beta", projectSub: "p-beta" }, onOpenProject });
    const remountedProjects = host.querySelector('section[data-work-section="projects"]')!;
    expect(remountedProjects.querySelector('[role="group"][aria-label="Beta 的任务"]')).not.toBeNull();
    const activeLink = remountedProjects.querySelector<HTMLAnchorElement>('a[href="#work/project/p-beta"]')!;
    expect(activeLink.getAttribute("aria-current")).toBe("page");

    // Clicking the already-active project row toggles collapse while still keeping project navigation.
    await click(activeLink);
    expect(remountedProjects.querySelector('[role="group"][aria-label="Beta 的任务"]')).toBeNull();
    expect(JSON.parse(window.localStorage.getItem("looper.work.expandedProjects") ?? "[]")).toEqual([]);
  });

  it("collapses Active section by default when empty, and persists manual toggles in localStorage", async () => {
    openItems = [];
    await show();
    const activeSection = host.querySelector('section[data-work-section="active"]')!;
    expect(activeSection.getAttribute("data-open")).toBe("false");

    const toggleBtn = activeSection.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
    await click(toggleBtn);
    expect(activeSection.getAttribute("data-open")).toBe("true");
    expect(window.localStorage.getItem("looper.work.section.active")).toBe("true");

    // Collapse Sessions and verify persistence across remount.
    const sessionsToggle = host.querySelector<HTMLButtonElement>('section[data-work-section="sessions"] button[aria-expanded]')!;
    await click(sessionsToggle);
    expect(window.localStorage.getItem("looper.work.section.sessions")).toBe("false");

    act(() => root.unmount());
    root = createRoot(host);
    await show();
    expect(host.querySelector('section[data-work-section="sessions"]')?.getAttribute("data-open")).toBe("false");
    expect(host.querySelector('section[data-work-section="active"]')?.getAttribute("data-open")).toBe("true");
  });

  it("expands Recent Completed on click, exposes filters, and paginates full list", async () => {
    await show();
    const ended = host.querySelector('[aria-label="最近完成"]')!;
    expect(ended.querySelector("select")).toBeNull();

    const endedToggle = ended.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
    await click(endedToggle);
    expect(window.localStorage.getItem("looper.work.section.ended")).toBe("true");
    expect(ended.querySelectorAll("select")).toHaveLength(2);

    await click(button(ended, "加载更多"));
    await click(button(ended, "加载更多"));
    const hrefs = [...ended.querySelectorAll("a")].map((link) => link.getAttribute("href"));
    expect(hrefs).toEqual(["#work/task/e1", "#work/task/e2", "#work/task/e3", "#work/task/e4", "#work/task/e5"]);
    expect(ended.textContent).not.toContain("加载更多");
  });

  it("sections and rows in Active group, separating unstarted drafts from active tasks", async () => {
    await show();
    expect(host.textContent).toContain("前台协同");
    expect(host.textContent).toContain("后台执行");
    const open = host.querySelector('[aria-label="进行中任务"]')!;
    expect([...open.querySelectorAll("[data-work-group]")].map((item) => item.getAttribute("data-work-group"))).toEqual([
      "needs_you",
      "active",
      "unstarted",
      "waiting",
    ]);
    const needsYou = open.querySelector('[data-work-group="needs_you"]')!;
    const active = open.querySelector('[data-work-group="active"]')!;
    const unstarted = open.querySelector('[data-work-group="unstarted"]')!;
    const waiting = open.querySelector('[data-work-group="waiting"]')!;
    expect([...needsYou.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual(["Alpha wait", "Still running", "Approve spend"]);
    expect([...active.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual(["Beta new"]);
    expect([...unstarted.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual([expect.stringContaining("未命名任务")]);
    expect(unstarted.querySelector("button")?.textContent).toContain("未启动草稿 · 1");
    expect(needsYou.querySelector("h2")?.textContent).toBe("等你回复 · 共 4");
    expect(needsYou.querySelector('a[href="#work/task/t-a1"] [data-gate-question]')?.textContent).toBe("Which database?");
    expect(waiting.querySelector("button")?.textContent).toContain("等待中 · 5");
    expect(waiting.querySelector("button")?.getAttribute("aria-expanded")).toBe("false");
  });

  it("supports 1-click delete for draft tasks, inline confirm delete for non-draft tasks, and archive via tasks/done", async () => {
    openItems = [
      task({ task_id: "t-draft", title: "Draft memo", status: "draft", group: "ready" }),
      task({ task_id: "t-init", title: "Init task", status: "init", group: "ready" }),
    ];
    const onOpenManager = vi.fn();
    await show({ selection: { kind: "task", taskId: "t-draft" }, onOpenManager });

    const unstarted = host.querySelector('[data-work-group="unstarted"]')!;
    // Action buttons are siblings of <a>, never nested inside <a>.
    const draftLink = unstarted.querySelector<HTMLAnchorElement>('a[href="#work/task/t-draft"]')!;
    expect(draftLink.querySelector("button")).toBeNull();

    // 1-click delete for draft task.
    const delDraftBtn = unstarted.querySelector<HTMLButtonElement>('button[aria-label="删除任务 Draft memo"]')!;
    await click(delDraftBtn);
    expect(calls.some((c) => c.url.includes("tasks/delete") && c.body.task_id === "t-draft")).toBe(true);
    expect(onOpenManager).toHaveBeenCalledWith("manager");

    // Archive button prefers /api/v1/tasks/archive (falls back to /api/v1/tasks/done only on 404).
    const archiveInitBtn = unstarted.querySelector<HTMLButtonElement>('button[aria-label="归档任务 Init task"]')!;
    await click(archiveInitBtn);
    expect(calls.some((c) => c.url.includes("tasks/archive") && c.body.task_id === "t-init")).toBe(true);

    // Non-draft delete uses inline confirm (no window.confirm).
    calls.length = 0;
    const delInitBtn = unstarted.querySelector<HTMLButtonElement>('button[aria-label="删除任务 Init task"]')!;
    await click(delInitBtn);
    expect(calls.some((c) => c.url.includes("tasks/delete"))).toBe(false);
    await click(button(unstarted, "确认"));
    expect(calls.some((c) => c.url.includes("tasks/delete") && c.body.task_id === "t-init")).toBe(true);
  });

  it("renders 待确认门禁 (User Gates) module inside WorkList and opens gates/tasks in-place", async () => {
    gateRows = [
      {
        task: { task_id: "t-g1", name: "Release check", status: "waiting_user", group: "needs_you", project_id: "p-beta", project_name: "Beta" },
        gate: { step_id: "s-1", step: "confirm-release", state: "open" },
        agenda_open: 2,
        last_message: null,
      },
    ];
    const onOpenTask = vi.fn();
    const onOpenGates = vi.fn();
    await show({ onOpenTask, onOpenGates });

    const gatesSection = host.querySelector('section[aria-label="User Gates"]')!;
    expect(gatesSection).not.toBeNull();
    expect(gatesSection.getAttribute("data-open")).toBe("true");
    expect(gatesSection.textContent).toContain("待确认门禁");
    expect(gatesSection.textContent).toContain("Release check");

    const gateLink = gatesSection.querySelector<HTMLAnchorElement>('a[href="#work/task/t-g1"]')!;
    await click(gateLink);
    expect(onOpenTask).toHaveBeenCalledWith("t-g1");

    const allGatesBtn = gatesSection.querySelector<HTMLButtonElement>('button[aria-label="查看全部门禁"]')!;
    await click(allGatesBtn);
    expect(onOpenGates).toHaveBeenCalledTimes(1);
  });

  it("expands waiting when the selected task is in that group", async () => {
    openCursor = "more-open";
    await show();
    const waiting = host.querySelector('[data-work-group="waiting"]')!;
    await click(button(waiting, "等待中"));
    expect(waiting.querySelector('a[href="#work/task/t-wait"]')).not.toBeNull();

    act(() => root.unmount());
    root = createRoot(host);
    await show({ selection: { kind: "task", taskId: "t-wait" } });
    const selected = host.querySelector('[data-work-group="waiting"]')!;
    expect(selected.querySelector("button")?.getAttribute("aria-expanded")).toBe("true");
    expect(selected.querySelector('a[href="#work/task/t-wait"]')).not.toBeNull();
  });

  it("degrades cleanly when select or work_list operations are unavailable", async () => {
    missingSelect = true;
    await act(async () => { root.render(<WorkPage sub="" onNavigate={() => {}} />); });
    await settle();
    const searchBtn = host.querySelector<HTMLButtonElement>('button[aria-label="查找会话或任务"]')!;
    expect(searchBtn.disabled).toBe(true);
    expect(host.textContent).toContain(FIND_UNAVAILABLE);
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true })); });
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    act(() => root.unmount());
    root = createRoot(host);
    missingList = true;
    missingSelect = false;
    await show();
    const again = host.querySelector('[aria-label="进行中任务"]')!;
    expect(again.textContent).toContain("此服务器尚不支持进行中任务。");
  });

  it("falls back to /api/v1/tasks/done when /api/v1/tasks/archive is missing, archives stopped tasks in project tree, and restores archived tasks", async () => {
    const baseHandler = handler;
    let archivedList: WorkTask[] = [
      task({ task_id: "t-arch-1", title: "Archived memo", status: "stopped", group: "archived", project_name: "Beta" }),
    ];
    handler = (url, method, body) => {
      if (url.includes("tasks/archived_list")) {
        return { status: 200, body: { status: "ok", result: { items: archivedList } } };
      }
      if (url.includes("tasks/archive")) {
        return { status: 404, body: { status: "error", error: { code: "not_found", message: `no POST ${url}` } } };
      }
      if (url.includes("tasks/unarchive")) {
        archivedList = archivedList.filter((item) => item.task_id !== body.task_id);
        return { status: 200, body: { status: "ok", result: { task_id: body.task_id, archived: false } } };
      }
      if (url.includes("tasks/page")) {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              tasks: [
                ...PROJECT_TASKS_PAGE_1,
                {
                  ...PROJECT_TASKS_PAGE_1[0],
                  task_id: "pt-stopped",
                  name: "Stopped build",
                  requirement: "Stopped build",
                  status: "stopped",
                  group: "attention",
                },
                {
                  ...PROJECT_TASKS_PAGE_1[0],
                  task_id: "t-arch-1",
                  name: "Archived memo",
                  requirement: "Archived memo",
                  status: "stopped",
                  group: "archived",
                },
              ],
              next_before: null,
              counts: {},
              hidden_scheduled: 0,
            },
          },
        };
      }
      return baseHandler(url, method, body);
    };

    window.localStorage.setItem("looper.work.expandedProjects", JSON.stringify(["p-beta"]));
    await show();

    // Project task tree hides already-archived task IDs and shows hover archive button on stopped child task.
    const tree = host.querySelector('[role="group"][aria-label="Beta 的任务"]')!;
    expect(tree.querySelector('a[href="#work/task/t-arch-1"]')).toBeNull();
    const archiveStoppedBtn = tree.querySelector<HTMLButtonElement>('button[aria-label="归档任务 Stopped build"]')!;
    expect(archiveStoppedBtn).not.toBeNull();
    await click(archiveStoppedBtn);
    expect(calls.some((c) => c.url.includes("tasks/archive") && c.body.task_id === "pt-stopped")).toBe(true);
    expect(calls.some((c) => c.url.includes("tasks/done") && c.body.task_id === "pt-stopped")).toBe(true);

    // Bottom Archived tasks section is collapsed by default and supports one-click restore.
    const archivedSection = host.querySelector('section[data-work-section="archived"]')!;
    expect(archivedSection).not.toBeNull();
    expect(archivedSection.getAttribute("data-open")).toBe("false");
    expect(archivedSection.textContent).toContain("已归档任务 (1)");

    await click(archivedSection.querySelector<HTMLButtonElement>("button[aria-expanded]")!);
    const restoreBtn = archivedSection.querySelector<HTMLButtonElement>('button[aria-label="恢复任务 Archived memo"]')!;
    expect(restoreBtn).not.toBeNull();
    await click(restoreBtn);
    expect(calls.some((c) => c.url.includes("tasks/unarchive") && c.body.task_id === "t-arch-1")).toBe(true);
    expect(host.querySelector('section[data-work-section="archived"]')).toBeNull();
  });

  it("renders pure English copy in WorkList when looper.locale is set to en", async () => {
    window.localStorage.setItem("looper.locale", "en");
    await show();
    expect(host.textContent).toContain("Collaboration");
    expect(host.textContent).toContain("Background");
    expect(host.textContent).toContain("Last 3 days");
    expect(host.textContent).toContain("Projects");
    expect(host.textContent).toContain("User Gates");
    expect(host.textContent).toContain("Background tasks");
    expect(host.textContent).toContain("Unstarted drafts · 1");
    expect(host.textContent).toContain("Recently completed");
  });

  it("defaults '仅近 3 天' checkbox to checked, persists toggle, sends since_days/sort to tasks/page, and enforces strict 4-tier priority order", async () => {
    const baseHandler = handler;
    const allProjectTasks = [
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-done-new", name: "Completed newest", status: "completed", group: "completed", created_at: hoursAgo(1), updated_at: hoursAgo(1) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-cancel", name: "Cancelled task", status: "cancelled", group: "cancelled", created_at: hoursAgo(2), updated_at: hoursAgo(2) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-wait-user", name: "Waiting user", status: "waiting_user", group: "needs_you", created_at: hoursAgo(3), updated_at: hoursAgo(3) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-init", name: "Init task", status: "init", group: "ready", created_at: hoursAgo(4), updated_at: hoursAgo(4) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-exec", name: "Executing task", status: "executing", group: "in_progress", created_at: hoursAgo(5), updated_at: hoursAgo(5) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-run-old", name: "Running older", status: "running", group: "in_progress", created_at: hoursAgo(10), updated_at: hoursAgo(10) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-failed", name: "Failed task", status: "failed", group: "attention", created_at: hoursAgo(20), updated_at: hoursAgo(20) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-stopped", name: "Stopped newer", status: "stopped", group: "attention", created_at: hoursAgo(6), updated_at: hoursAgo(6) },
      { ...PROJECT_TASKS_PAGE_1[0], task_id: "pt-old-5d", name: "Old 5d task", status: "completed", group: "completed", created_at: daysAgo(5), updated_at: daysAgo(5) },
    ];
    handler = (url, method, body) => {
      if (url.includes("tasks/page")) {
        const sinceDays = typeof body.since_days === "number" ? body.since_days : null;
        const cutoff = sinceDays ? Date.now() - sinceDays * 24 * 60 * 60 * 1000 : 0;
        const rows = sinceDays
          ? allProjectTasks.filter((t) => Date.parse(t.updated_at) >= cutoff)
          : allProjectTasks;
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              tasks: rows,
              next_before: null,
              counts: { completed: rows.length },
              hidden_scheduled: 0,
            },
          },
        };
      }
      return baseHandler(url, method, body);
    };

    vi.mocked(useProjects).mockReturnValue({
      projects: [{ project_id: "p-beta", name: "Beta", work_dir: "/repo/beta", task_count: 953, active_count: 0 } as never],
      projectsRoot: "",
      error: "",
      reload: vi.fn(),
    });
    window.localStorage.setItem("looper.work.expandedProjects", JSON.stringify(["p-beta"]));

    await show();

    // Checkbox is checked by default.
    const checkbox = host.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(checkbox).not.toBeNull();
    expect(checkbox.checked).toBe(true);
    expect(host.textContent).toContain("仅近 3 天");

    // First tasks/page request carries limit: 50, sort: "priority", since_days: 3.
    const firstPageCall = calls.find((c) => c.url.includes("tasks/page"));
    expect(firstPageCall?.body).toMatchObject({
      project_id: "p-beta",
      limit: 50,
      sort: "priority",
      since_days: 3,
    });

    // Strict 4-tier priority order: anomalous -> in progress -> waiting/pending -> completed; >3d hidden.
    const tree = host.querySelector('[role="group"][aria-label="Beta 的任务"]')!;
    expect([...tree.querySelectorAll<HTMLAnchorElement>("a")].map((a) => a.getAttribute("href"))).toEqual([
      "#work/task/pt-stopped",
      "#work/task/pt-failed",
      "#work/task/pt-exec",
      "#work/task/pt-run-old",
      "#work/task/pt-wait-user",
      "#work/task/pt-init",
      "#work/task/pt-done-new",
      "#work/task/pt-cancel",
    ]);
    expect(tree.querySelector('a[href="#work/task/pt-old-5d"]')).toBeNull();

    // Project count badge reflects the filtered non-archived count (8) instead of raw 953.
    const projLink = host.querySelector<HTMLAnchorElement>('a[href="#work/project/p-beta"]')!;
    expect(projLink.textContent).toContain("8");
    expect(projLink.textContent).not.toContain("953");

    // Unchecking persists to localStorage, omits since_days, and reveals the 5-day-old task.
    calls.length = 0;
    await click(checkbox);
    expect(checkbox.checked).toBe(false);
    expect(window.localStorage.getItem("looper.work.bgRecent3Days")).toBe("false");
    const uncheckedCall = calls.find((c) => c.url.includes("tasks/page"));
    expect(uncheckedCall?.body).toMatchObject({ project_id: "p-beta", limit: 50, sort: "priority" });
    expect(uncheckedCall?.body.since_days).toBeUndefined();
    expect(tree.querySelector('a[href="#work/task/pt-old-5d"]')).not.toBeNull();
    expect(projLink.textContent).toContain("9");

    // Persisted unchecked state survives remount.
    act(() => root.unmount());
    root = createRoot(host);
    await show();
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(false);
  });

  it("subtracts archived tasks from collapsed project badge and displays all 50 unarchived tasks", async () => {
    const baseHandler = handler;
    const fiftyTasks = Array.from({ length: 50 }, (_, idx) => ({
      ...PROJECT_TASKS_PAGE_1[0],
      task_id: `pt-live-${idx}`,
      name: `Live task ${idx}`,
      status: "completed",
      group: "completed",
      created_at: hoursAgo(1 + idx * 0.1),
      updated_at: hoursAgo(1 + idx * 0.1),
    }));
    const archivedRows = Array.from({ length: 10 }, (_, idx) =>
      task({ task_id: `pt-arch-${idx}`, title: `Archived ${idx}`, project_id: "p-beta", project_name: "Beta", status: "completed", group: "archived" }),
    );
    handler = (url, method, body) => {
      if (url.includes("tasks/archived_list")) {
        return { status: 200, body: { status: "ok", result: { items: archivedRows } } };
      }
      if (url.includes("tasks/page")) {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              tasks: fiftyTasks,
              next_before: null,
              counts: { completed: 50 },
              hidden_scheduled: 0,
            },
          },
        };
      }
      return baseHandler(url, method, body);
    };
    vi.mocked(useProjects).mockReturnValue({
      projects: [{ project_id: "p-beta", name: "Beta", work_dir: "/repo/beta", task_count: 60, active_count: 0 } as never],
      projectsRoot: "",
      error: "",
      reload: vi.fn(),
    });

    await show();

    // Collapsed project badge subtracts the 10 archived tasks (60 - 10 = 50).
    const projLink = host.querySelector<HTMLAnchorElement>('a[href="#work/project/p-beta"]')!;
    expect(projLink.textContent).toContain("50");
    expect(projLink.textContent).not.toContain("60");

    // Expanding shows all 50 non-archived tasks.
    await click(projLink);
    const tree = host.querySelector('[role="group"][aria-label="Beta 的任务"]')!;
    expect(tree.querySelectorAll("a")).toHaveLength(50);
  });
});
