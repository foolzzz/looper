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
  ProjectDialog: ({ onClose }: { onClose: () => void }) => (
    <div role="dialog" aria-label="New project">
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

let missingList = false;
let missingSelect = false;
let openCursor: string | null = null;
let openItems: WorkTask[] = OPEN;
let withTotals = true;

function answer(url: string, method: string, body: Record<string, unknown>): Answer {
  if (method === "GET" && url.includes("/select") && missingSelect) {
    return { status: 404, body: { status: "error", error: { code: "not_found", message: `no GET ${url}` } } };
  }
  if (method === "GET") return { status: 405, body: { status: "error", error: { code: "invalid", message: "use POST" } } };
  if (url.includes("manager_sessions/create")) {
    return { status: 200, body: { status: "ok", result: { session_id: "op-new-session", name: body.name, state: "active" } } };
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

    // Primary link defaults to 数字员工.
    const managerLink = sessionsSection.querySelector<HTMLAnchorElement>('a[href="#work/manager"]')!;
    expect(managerLink.textContent?.trim()).toBe("数字员工");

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

  it("renders Projects inside Work left pane and portals New project dialog to document.body", async () => {
    const onOpenProject = vi.fn();
    await show({ onOpenProject });
    const projectsSection = host.querySelector('section[data-work-section="projects"]')!;
    const projLink = projectsSection.querySelector<HTMLAnchorElement>('a[href="#projects/p-beta"]')!;
    expect(projLink.textContent).toContain("Beta");
    await click(projLink);
    expect(onOpenProject).toHaveBeenCalledWith("p-beta");

    await click(projectsSection.querySelector('button[aria-label="新建项目"]')!);
    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.parentElement).toBe(document.body);
    expect(host.querySelector('[role="dialog"]')).toBeNull();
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

  it("sections and rows in Active group", async () => {
    await show();
    const open = host.querySelector('[aria-label="进行中任务"]')!;
    expect([...open.querySelectorAll("[data-work-group]")].map((item) => item.getAttribute("data-work-group"))).toEqual(["needs_you", "active", "waiting"]);
    const needsYou = open.querySelector('[data-work-group="needs_you"]')!;
    const active = open.querySelector('[data-work-group="active"]')!;
    const waiting = open.querySelector('[data-work-group="waiting"]')!;
    expect([...needsYou.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual(["Alpha wait", "Still running", "Approve spend"]);
    expect([...active.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual(["Beta new", expect.stringContaining("未命名任务")]);
    expect(needsYou.querySelector("h2")?.textContent).toBe("等你回复 · 共 4");
    expect(needsYou.querySelector('a[href="#work/task/t-a1"] [data-gate-question]')?.textContent).toBe("Which database?");
    expect(waiting.querySelector("button")?.textContent).toBe("等待中 · 5");
    expect(waiting.querySelector("button")?.getAttribute("aria-expanded")).toBe("false");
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
});
