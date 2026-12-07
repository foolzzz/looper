// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkList } from "@/components/work-list";
import { WorkPage } from "@/pages/work";
import { useProjects } from "@/lib/use-projects";
import { DRAFTS_UNAVAILABLE, FIND_UNAVAILABLE, type WorkSchedule, type WorkTask } from "@/lib/work";

vi.mock("@/lib/use-projects", () => ({ useProjects: vi.fn() }));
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

const SCHEDULE: WorkSchedule = {
  schedule_id: "s1", name: "Nightly", project_id: "p-beta", project_name: "Beta", enabled: true,
  consecutive_failures: 3, last_success_at: null, last_task_id: "run-1", last_status: "failed",
  last_ended_at: "2026-11-24T01:00:00Z", running: true,
};

const ENDED: Record<string, { items: WorkTask[]; next_cursor: string | null }> = {
  "": { items: [task({ task_id: "e1" }), task({ task_id: "e2" })], next_cursor: "c1" },
  c1: { items: [task({ task_id: "e3" }), task({ task_id: "e4" })], next_cursor: "c2" },
  c2: { items: [task({ task_id: "e5" })], next_cursor: null },
};

let failSchedules = false;
let missingList = false;
let missingDraft = false;
let missingSelect = false;
let openCursor: string | null = null;
let scheduleCursor: string | null = null;
let withTotals = true;

function answer(url: string, method: string, body: Record<string, unknown>): Answer {
  if (method === "GET" && url.includes("create_draft") && missingDraft) {
    return { status: 404, body: { status: "error", error: { code: "not_found", message: `no GET ${url}` } } };
  }
  if (method === "GET" && url.includes("/select") && missingSelect) {
    return { status: 404, body: { status: "error", error: { code: "not_found", message: `no GET ${url}` } } };
  }
  if (method === "GET") return { status: 405, body: { status: "error", error: { code: "invalid", message: "use POST" } } };
  if (url.includes("tasks/work_list")) {
    if (missingList) return { status: 404, body: { status: "error", error: { code: "not_found", message: `no POST ${url}` } } };
    if (body.section === "schedules" && failSchedules) {
      return { status: 500, body: { status: "error", error: { code: "unavailable", message: "database unavailable" } } };
    }
    if (body.section === "open") {
      return { status: 200, body: { status: "ok", result: {
        items: OPEN, next_cursor: openCursor, counts: OPEN_COUNTS,
        ...(withTotals ? { needs_you_total: 4 } : {}),
      } } };
    }
    if (body.section === "schedules") {
      return { status: 200, body: { status: "ok", result: {
        schedules: [SCHEDULE], next_cursor: scheduleCursor,
        ...(withTotals ? { failing_total: 2 } : {}),
      } } };
    }
    const page = ENDED[String(body.cursor ?? "")] ?? ENDED[""];
    return { status: 200, body: { status: "ok", result: page } };
  }
  if (url.includes("tasks/page")) {
    return { status: 200, body: { status: "ok", result: { tasks: [{ task_id: "run-1", name: "Nightly run", status: "failed" }], next_before: null, counts: {}, hidden_scheduled: 0 } } };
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
async function show() {
  await act(async () => {
    root.render(
      <WorkList selection={{ kind: "manager" }} preferredProjectId={null} onOpenTask={vi.fn()} onOpenManager={vi.fn()}
        onFinder={vi.fn()} onFind={vi.fn()} />,
    );
  });
  await settle();
}

beforeEach(() => {
  calls.length = 0;
  failSchedules = false;
  missingList = false;
  missingDraft = false;
  missingSelect = false;
  openCursor = null;
  scheduleCursor = null;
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
    projects: [{ project_id: "p-beta", name: "Beta", work_dir: "", task_count: 1, active_count: 0 } as never],
    projectsRoot: "", error: "", reload: vi.fn(),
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

describe("Work list", () => {
  it("names the page 工作台 and pins 管家 before conversations named after their tasks", async () => {
    await show();
    expect(host.querySelector("h1")?.textContent).toBe("工作台");
    const links = [...host.querySelectorAll("a")];
    expect(links[0].textContent?.trim()).toBe("管家");
    expect(links[0].getAttribute("href")).toBe("#work/manager");
    const list = host.querySelector('[aria-label="工作台任务"]')!;
    expect(list.contains(links[0])).toBe(false);
    expect(links[1].querySelector("[data-task-title]")?.textContent).toBe("Alpha wait");
  });

  it("uses Chinese for list controls and schedule status", async () => {
    await show();
    for (const text of ["新建任务", "查找任务", "管家", "进行中", "定时任务", "最近完成", "失败共 2", "共 4", "有任务在跑"]) {
      expect(host.textContent + host.querySelector("input")?.getAttribute("placeholder")).toContain(text);
    }
    expect(host.textContent).not.toMatch(/New task|Manager|Schedules|Unseen|Failed|Running/);
  });

  it("full list reachable", async () => {
    await show();
    const ended = host.querySelector('[aria-label="最近完成"]')!;
    await click(button(ended, "加载更多"));
    await click(button(ended, "加载更多"));
    const hrefs = [...ended.querySelectorAll("a")].map((link) => link.getAttribute("href"));
    expect(hrefs).toEqual(["#work/task/e1", "#work/task/e2", "#work/task/e3", "#work/task/e4", "#work/task/e5"]);
    expect(new Set(hrefs).size).toBe(hrefs.length);
    expect(ended.textContent).not.toContain("加载更多");
  });

  it("sections and rows", async () => {
    await show();
    const open = host.querySelector('[aria-label="进行中任务"]')!;
    expect([...open.querySelectorAll("[data-work-group]")].map((item) => item.getAttribute("data-work-group"))).toEqual(["needs_you", "active", "waiting"]);
    const needsYou = open.querySelector('[data-work-group="needs_you"]')!;
    const active = open.querySelector('[data-work-group="active"]')!;
    const waiting = open.querySelector('[data-work-group="waiting"]')!;
    expect([...needsYou.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual(["Alpha wait", "Still running", "Approve spend"]);
    expect([...active.querySelectorAll("[data-task-title]")].map((item) => item.textContent)).toEqual(["Beta new", expect.stringContaining("未命名任务")]);
    expect(active.textContent).toContain("运行中");
    expect(active.textContent).toContain("未读");
    expect(needsYou.querySelector("h2")?.textContent).toBe("等你回复 · 共 4");
    expect(needsYou.querySelector('a[href="#work/task/t-a1"] [data-gate-question]')?.textContent).toBe("Which database?");
    expect(needsYou.querySelector('a[href="#work/task/t-exec"] [data-gate-question]')?.textContent).toBe("Ship this build?");
    expect(needsYou.querySelector('a[href="#work/task/t-budget"] [data-gate-question]')).toBeNull();
    expect(active.querySelector("[data-gate-question]")).toBeNull();
    expect(needsYou.textContent).toContain("等你回复 (2)");
    expect(needsYou.textContent?.match(/等你回复/g)).toHaveLength(2);
    expect(waiting.querySelector("a")).toBeNull();
    expect(waiting.querySelector("button")?.textContent).toBe("等待中 · 5");
    expect(waiting.querySelector("button")?.getAttribute("aria-expanded")).toBe("false");
    expect(needsYou.querySelector('a[href="#work/task/t-a1"] [data-project-label]')?.textContent).toBe("Alpha");
    expect(active.querySelector('a[href="#work/task/t-b1"] [data-project-label]')?.textContent).toBe("Beta");
    const openCalls = calls.filter((call) => call.url.includes("work_list") && call.body.section === "open");
    const scheduleCalls = calls.filter((call) => call.url.includes("work_list") && call.body.section === "schedules");
    expect(openCalls).toHaveLength(1);
    expect(scheduleCalls).toHaveLength(1);
    const schedules = host.querySelector('[aria-label="定时任务"]')!;
    const entry = schedules.querySelector("[data-schedules-entry]")!;
    expect(entry.getAttribute("href")).toBe("#schedules");
    expect(entry.textContent).toBe("定时任务 · 失败共 2 · 有任务在跑");
    expect(entry.className).not.toContain("mx-");
    expect(entry.className).toContain("px-3");
    expect(schedules.querySelector("a[href^='#work/task/']")).toBeNull();
    expect(calls.some((call) => call.url.includes("/tasks/page"))).toBe(false);
    expect(host.querySelector('[aria-label="最近完成"]')?.textContent).toContain("最近完成");
  });

  it("expands waiting when the selected task is in that group and labels an unfinished page as loaded", async () => {
    openCursor = "more-open";
    scheduleCursor = "more-schedules";
    await show();
    const waiting = host.querySelector('[data-work-group="waiting"]')!;
    expect(waiting.querySelector("button")?.textContent).toBe("等待中 · 5");
    expect(waiting.textContent).not.toContain("已加载");
    expect(host.querySelector('[data-work-group="needs_you"] h2')?.textContent).toBe("等你回复 · 共 4");
    expect(host.querySelector("[data-schedules-entry]")?.textContent).toBe("定时任务 · 失败共 2 · 有任务在跑");
    expect(host.textContent).not.toContain("已加载");
    await click(button(waiting, "等待中"));
    expect(waiting.querySelector('a[href="#work/task/t-wait"]')).not.toBeNull();
    expect(waiting.querySelector('a[href="#work/task/t-wait"] [data-project-label]')?.textContent).toBe("Gamma");

    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(
        <WorkList selection={{ kind: "task", taskId: "t-wait" }} preferredProjectId={null} onOpenTask={vi.fn()} onOpenManager={vi.fn()}
          onFinder={vi.fn()} onFind={vi.fn()} />,
      );
    });
    await settle();
    const selected = host.querySelector('[data-work-group="waiting"]')!;
    expect(selected.querySelector("button")?.getAttribute("aria-expanded")).toBe("true");
    expect(selected.querySelector('a[href="#work/task/t-wait"]')).not.toBeNull();
    await click(button(selected, "等待中"));
    expect(selected.querySelector('a[href="#work/task/t-wait"]')).not.toBeNull();
  });

  it("does not keep a total the latest page left out", async () => {
    window.sessionStorage.setItem("looper.work.pages.open::", "2");
    window.sessionStorage.setItem("looper.work.pages.schedules::", "2");
    const seen = { open: 0, schedules: 0 };
    handler = (url, method, body) => {
      if (url.includes("tasks/work_list") && body.section === "open") {
        seen.open += 1;
        const first = seen.open === 1;
        return { status: 200, body: { status: "ok", result: {
          items: first ? OPEN : [], next_cursor: first ? "more-open" : null, counts: OPEN_COUNTS,
          ...(first ? { needs_you_total: 9 } : {}),
        } } };
      }
      if (url.includes("tasks/work_list") && body.section === "schedules") {
        seen.schedules += 1;
        const first = seen.schedules === 1;
        return { status: 200, body: { status: "ok", result: {
          schedules: first ? [SCHEDULE] : [], next_cursor: first ? "more-schedules" : null,
          ...(first ? { failing_total: 8 } : {}),
        } } };
      }
      return answer(url, method, body);
    };
    await show();
    expect(seen).toEqual({ open: 2, schedules: 2 });
    expect(host.querySelector('[data-work-group="needs_you"] h2')?.textContent).toBe("等你回复");
    expect(host.querySelector("[data-schedules-entry]")?.textContent).toBe("定时任务 · 已加载失败 1 · 有任务在跑");
    expect(host.textContent).not.toMatch(/共/);
    expect(host.querySelector("[data-schedules-entry]")?.textContent).not.toContain("失败 3");
  });

  it("does not call a loaded count a total when the response has no total", async () => {
    withTotals = false;
    openCursor = "more-open";
    scheduleCursor = "more-schedules";
    await show();
    expect(host.querySelector('[data-work-group="needs_you"] h2')?.textContent).toBe("等你回复 · 已加载 3");
    expect(host.querySelector("[data-schedules-entry]")?.textContent).toBe("定时任务 · 已加载失败 1 · 有任务在跑");
    expect(host.textContent).not.toMatch(/失败共|失败 3/);
  });

  it("counts loaded failing schedules instead of summing their consecutive failures", async () => {
    withTotals = false;
    handler = (url, method, body) => {
      if (url.includes("tasks/work_list") && body.section === "schedules") {
        return { status: 200, body: { status: "ok", result: {
          schedules: [
            { ...SCHEDULE, schedule_id: "s1", consecutive_failures: 4, running: false },
            { ...SCHEDULE, schedule_id: "s2", consecutive_failures: 0, running: false },
            { ...SCHEDULE, schedule_id: "s3", consecutive_failures: 2, running: true },
          ],
          next_cursor: null,
        } } };
      }
      return answer(url, method, body);
    };
    await show();
    const entry = host.querySelector("[data-schedules-entry]");
    expect(entry?.textContent).toBe("定时任务 · 已加载失败 2 · 有任务在跑");
    expect(entry?.textContent).not.toMatch(/失败 6|失败共|失败 4/);
  });

  it("degrades", async () => {
    failSchedules = true;
    missingDraft = true;
    missingSelect = true;
    await act(async () => { root.render(<WorkPage sub="" onNavigate={() => {}} />); });
    await settle();
    const open = host.querySelector('[aria-label="进行中任务"]')!;
    const schedules = host.querySelector('[aria-label="定时任务"]')!;
    expect(open.textContent).toContain("Beta new");
    expect(schedules.textContent).toContain("database unavailable");
    expect(schedules.querySelector('[role="alert"]')).not.toBeNull();
    failSchedules = false;
    await click(button(schedules, "重试"));
    expect(schedules.textContent).toContain("定时任务 · 失败共 2");
    expect(schedules.textContent).not.toContain("database unavailable");
    const draft = button(host, "新建任务");
    expect(draft.disabled).toBe(true);
    expect(host.textContent).toContain(DRAFTS_UNAVAILABLE);
    const search = host.querySelector('input[aria-label="查找任务"]') as HTMLInputElement;
    expect(search.disabled).toBe(true);
    expect(host.textContent).toContain(FIND_UNAVAILABLE);
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true })); });
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    act(() => root.unmount());
    root = createRoot(host);
    missingList = true;
    missingDraft = false;
    missingSelect = false;
    await show();
    const again = host.querySelector('[aria-label="进行中任务"]')!;
    expect(again.textContent).toContain("此服务器尚不支持进行中任务。");
    expect(again.textContent).not.toContain("暂无进行中任务");
  });
});
