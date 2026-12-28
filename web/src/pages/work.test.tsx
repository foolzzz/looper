// @vitest-environment happy-dom
import { act, useState, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "@/App";
import { Sidebar } from "@/components/sidebar";
import { WaitingGatesProvider } from "@/lib/use-waiting-gates";
import { fetchGates, fetchOverview, fetchProjectsList, fetchTasks } from "@/lib/api";
import { intentsSettingsGet } from "@/lib/api-leads";
import { attentionSettingsGet, fetchAttention } from "@/lib/api-attention";
import { V1Error } from "@/lib/v1";
import { useLedger } from "@/lib/use-ledger";
import { useProjects } from "@/lib/use-projects";
import { WorkPage } from "@/pages/work";
import { workProjectSub, workSelection, workSubFromHash, workViewSub, type WorkTask } from "@/lib/work";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchGates: vi.fn(), fetchProjectsList: vi.fn(), fetchOverview: vi.fn(), fetchTasks: vi.fn(),
}));
vi.mock("@/lib/api-leads", () => ({ intentsSettingsGet: vi.fn() }));
vi.mock("@/lib/api-attention", () => ({
  attentionSettingsGet: vi.fn(), fetchAttention: vi.fn(),
  isAttentionOff: (err: unknown) => err instanceof V1Error && err.status === 409,
}));
vi.mock("@/lib/use-ledger", () => ({
  LedgerProvider: ({ children }: { children: ReactNode }) => children,
  useLedger: vi.fn(),
}));
vi.mock("@/lib/use-projects", () => ({ useProjects: vi.fn() }));
vi.mock("@/components/sign-out", () => ({ SignOut: () => null }));
vi.mock("@/components/project-dialog", () => ({ ProjectDialog: () => null }));
vi.mock("@/components/claude-check-banner", () => ({ ClaudeCheckBanner: () => null }));
vi.mock("@/components/drain-banner", () => ({ DrainBanner: () => null }));
vi.mock("@/lib/session", async (original) => ({
  ...await original<typeof import("@/lib/session")>(),
  useSessionEnded: () => false,
}));
vi.mock("@/pages/dashboard", () => ({ DashboardPage: () => <div>Dashboard view</div> }));
vi.mock("@/pages/tasks", async (original) => ({
  ...await original<typeof import("@/pages/tasks")>(),
  TasksPage: ({ sub, query, onNavigate }: { sub: string; query: string; onNavigate?: (sub: string, query?: string) => void }) => (
    <div data-mock-page="tasks" data-sub={sub} data-query={query}>
      <span>Embedded Tasks {sub}|{query}</span>
      <a href="#schedules/s-1" onClick={(e) => e.stopPropagation()}>Schedule badge</a>
      <a href="#tasks/t-b1?tab=pipeline&step=w1" onClick={(e) => e.stopPropagation()}>Failed check</a>
      <button type="button" onClick={() => onNavigate?.("", "project=p-beta")}>Filter Beta</button>
    </div>
  ),
}));
vi.mock("@/pages/gates", () => ({
  GatesPage: ({ query, onQuery }: { query: string; onQuery: (q: string) => void }) => (
    <div data-mock-page="gates" data-query={query}>
      <span>Embedded Gates {query}</span>
      <button type="button" onClick={() => onQuery("state=open")}>Open gates</button>
    </div>
  ),
}));
vi.mock("@/pages/schedules", () => ({
  SchedulesPage: ({ sub, query, onNavigate }: { sub: string; query: string; onNavigate: (sub: string, query?: string) => void }) => (
    <div data-mock-page="schedules" data-sub={sub} data-query={query}>
      <span>Embedded Schedules {sub}|{query}</span>
      <a href="#projects/p-beta">Schedule project</a>
      <button type="button" onClick={() => onNavigate("s-2")}>Open s-2</button>
    </div>
  ),
}));
vi.mock("@/pages/message-stream", () => ({
  MessageStreamPage: ({ query = "" }: { query?: string }) => (
    <div data-mock-page="messages" data-query={query}>Embedded Messages {query}</div>
  ),
}));
vi.mock("@/pages/intents", () => ({
  IntentsPage: () => <div data-mock-page="intents">Embedded Intents</div>,
}));
vi.mock("@/pages/digital-employee-hub", () => ({
  DigitalEmployeeHubPage: () => <div data-mock-page="employee">Embedded Digital Employee Hub</div>,
}));
vi.mock("@/pages/memory", () => ({
  MemoryPage: ({ sub = "" }: { sub?: string }) => (
    <div data-mock-page="memory" data-sub={sub}>Embedded Memory {sub}</div>
  ),
}));
vi.mock("@/pages/ledger", () => ({
  LedgerPage: ({ query = "", onQuery }: { query?: string; onQuery: (q: string, replace?: boolean) => void }) => (
    <div data-mock-page="ledger" data-query={query}>
      <span>Embedded Ledger {query}</span>
      <button type="button" onClick={() => onQuery("status=done")}>Done ledger</button>
    </div>
  ),
}));
vi.mock("@/pages/settings", () => ({
  SettingsPage: ({ sub }: { sub: string }) => <div data-mock-page="settings" data-sub={sub}>Embedded Settings {sub}</div>,
}));
vi.mock("@/pages/project", () => ({
  ProjectPage: ({ sub, onNavigate }: { sub: string; onNavigate: (sub: string) => void }) => (
    <div data-mock-page="project" data-sub={sub}>
      <span>Embedded Project {sub}</span>
      <button type="button" onClick={() => onNavigate(`${sub.split("/")[0]}/knowledge`)}>Knowledge tab</button>
      <a href="#tasks?project=p-beta">All tasks in this project</a>
      <a href="#tasks/t-b1">Open task beta</a>
      <a href="#tasks/t-b1?tab=pipeline&step=w1">Step w1</a>
      <a href="#schedules">Schedules link</a>
      <a href="#ledger?status=open">Ledger link</a>
      <a href="#gates?state=open">Gates link</a>
      <a href="#history/worker-1?task=t-b1">History link</a>
      <a href="#settings/providers">Settings link</a>
    </div>
  ),
}));
vi.mock("@/pages/agent-history", () => ({
  AgentHistoryPage: ({ sub, query = "" }: { sub: string; query?: string }) => (
    <div data-mock-page="history" data-sub={sub} data-query={query}>Embedded History {sub}|{query}</div>
  ),
  historyHref: () => "#history",
  isHistoryRole: () => false,
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

interface Answer { status: number; body: unknown }
type Handler = (url: string, method: string, body: Record<string, unknown>) => Answer | Promise<Answer>;

let handler: Handler = () => ({ status: 200, body: { status: "ok", result: {} } });
const calls: { url: string; body: Record<string, unknown> }[] = [];

function task(partial: Partial<WorkTask> & Pick<WorkTask, "task_id">): WorkTask {
  return {
    title: "Beta new", project_id: "p-beta", project_name: "Beta", status: "running", group: "in_progress",
    last_activity_at: "2026-11-24T00:00:00Z", last_seq: 7, waiting_gates: 0, needs_you: false, unseen: true, ...partial,
  };
}

const OPEN = [
  task({ task_id: "t-b1" }),
  task({
    task_id: "t-a1", title: "Alpha wait", project_id: "p-alpha", project_name: "Alpha",
    status: "waiting_user", group: "needs_you", needs_you: true, waiting_gates: 2, unseen: false, last_seq: 3,
  }),
];

function workHandler(url: string, method: string, body: Record<string, unknown>): Answer {
  if (method === "GET") return { status: 405, body: { status: "error", error: { code: "invalid", message: "use POST" } } };
  if (url.includes("task_conversations/get")) return { status: 200, body: { status: "ok", result: { enabled: false } } };
  if (url.includes("tasks/work_list")) {
    return { status: 200, body: { status: "ok", result: body.section === "open" ? { items: OPEN, next_cursor: null } : { items: [], schedules: [], next_cursor: null } } };
  }
  if (url.includes("tasks/detail")) return { status: 200, body: { status: "ok", result: OPEN.find(task => task.task_id === body.task_id) } };
  if (url.includes("tasks/activity")) return { status: 200, body: { status: "ok", result: { activity: [{ seq: 7 }] } } };
  if (url.includes("tasks/mark_seen")) return { status: 200, body: { status: "ok", result: {} } };
  if (url.includes("tasks/select")) return { status: 200, body: { status: "ok", result: { kind: "none", searched: {} } } };
  return { status: 200, body: { status: "ok", result: {} } };
}

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}
async function render(node: ReactNode) {
  await act(async () => { root.render(node); });
  await settle();
}

beforeEach(() => {
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
  calls.length = 0;
  handler = workHandler;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
    calls.push({ url: String(url), body });
    const answer = await handler(String(url), method, body);
    return new Response(JSON.stringify(answer.body), { status: answer.status, headers: { "Content-Type": "application/json" } });
  }));
  vi.mocked(fetchProjectsList).mockResolvedValue({ projects: [], projects_root: "" });
  vi.mocked(fetchGates).mockResolvedValue({
    gates: [], total: 0, limit: 1, offset: 0, next_cursor: null, has_more: false,
    counts: { open: 0, waiting_user: 0, waiting_planner: 0, closed: 0, all: 0 },
  });
  vi.mocked(fetchOverview).mockResolvedValue({} as never);
  vi.mocked(fetchTasks).mockResolvedValue({ tasks: [], next_before: null, counts: {}, hidden_scheduled: 0 });
  vi.mocked(intentsSettingsGet).mockResolvedValue({ enabled: false, subscriptions: [] });
  vi.mocked(attentionSettingsGet).mockResolvedValue({ enabled: false });
  vi.mocked(fetchAttention).mockResolvedValue({ read_at: "", total: 0, sections: [] });
  vi.mocked(useLedger).mockReturnValue({
    enabled: false, count: null, stale: false, error: null, revision: 0, refresh: vi.fn(), changed: vi.fn(),
  });
  vi.mocked(useProjects).mockReturnValue({
    projects: [{ project_id: "p-beta", name: "Beta", work_dir: "", task_count: 1, active_count: 0 } as never],
    projectsRoot: "", error: "", reload: vi.fn(),
  });
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "#dashboard");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Work page shell", () => {
  it.each(["off", "missing", "offline"])("still mounts Work and falls back to the Planner thread when task_conversations is %s", async mode => {
    vi.stubGlobal("matchMedia", vi.fn(() => ({
      matches: true,
      media: "",
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })));
    handler = (url, method, body) => {
      if (url.includes("task_conversations/get")) {
        if (mode === "offline") throw new Error("Offline");
        if (mode === "missing") return { status: 404, body: { status: "error", error: { code: "not_found", message: `no POST ${url}` } } };
      }
      return workHandler(url, method, body);
    };
    window.history.replaceState(null, "", "#work/task/t-b1");
    await render(<App />);
    expect(window.location.hash).toBe("#work/task/t-b1");
    expect(host.textContent).not.toContain("Dashboard view");
    expect(host.querySelector('[aria-label="当前任务"] h1')?.textContent).toBe("Beta new");
    const threads = calls.filter(call => call.url.includes("operator_chat/messages")).map(call => call.body.session_id);
    expect(threads.length).toBeGreaterThan(0);
    expect(new Set(threads)).toEqual(new Set(["planner-t-b1"]));
  });

  it("always shows Work in sidebar even when task_conversations is off, missing or offline", async () => {
    const show = async () => {
      await render(
        <WaitingGatesProvider>
          <Sidebar activePage="dashboard" activeSettingsPage={null} activeProjectId={null} onNavigate={vi.fn()}
            onOpenProject={vi.fn()} onOpenSettings={vi.fn()} open onClose={vi.fn()} />
        </WaitingGatesProvider>,
      );
      const nav = host.querySelector("nav");
      expect(nav).not.toBeNull();
      const labels = [...nav!.querySelectorAll("button")].map(b => b.textContent ?? "");
      expect(labels).toEqual(["Work 工作台", "Bots"]);
      expect(labels).not.toContain("Chat");
      expect(labels.some(label => label.includes("Needs you"))).toBe(false);
    };
    await show();
    act(() => root.unmount());
    root = createRoot(host);
    handler = () => { throw new Error("offline"); };
    await show();
    act(() => root.unmount());
    root = createRoot(host);
    handler = (url) => ({
      status: 404,
      body: { status: "error", error: { code: "not_found", message: `no POST ${url}` } },
    });
    await show();
  });

  it("mounts Work immediately while task_conversations/get is still pending", async () => {
    let release: ((answer: Answer) => void) | null = null;
    handler = (url, method, body) => {
      if (url.includes("task_conversations/get")) {
        return new Promise<Answer>((resolve) => { release = resolve; });
      }
      return workHandler(url, method, body);
    };
    window.history.replaceState(null, "", "#work/task/t-b1");
    await render(<App />);
    expect(window.location.hash).toBe("#work/task/t-b1");
    expect(host.querySelector('button[aria-label="新建会话"]')).not.toBeNull();
    expect(host.querySelector("nav")!.textContent).toContain("Work 工作台");
    await act(async () => { release?.({ status: 200, body: { status: "ok", result: { enabled: false } } }); });
    await settle();
    expect(window.location.hash).toBe("#work/task/t-b1");
    expect(host.textContent).not.toContain("Dashboard view");
  });

  // The task thread needs work mode and the task Manager's own switch; every other pair keeps the Planner.
  it.each([
    { enabled: true, manager_answers: true, thread: "task-chat:t-b1" },
    { enabled: true, manager_answers: false, thread: "planner-t-b1" },
    { enabled: true, manager_answers: undefined, thread: "planner-t-b1" },
    { enabled: false, manager_answers: true, thread: "planner-t-b1" },
  ])("opens $thread when work mode is $enabled and the task Manager answers $manager_answers", async ({ enabled, manager_answers, thread }) => {
    handler = (url, method, body) => url.includes("task_conversations/get")
      ? { status: 200, body: { status: "ok", result: { enabled, ...(manager_answers === undefined ? {} : { manager_answers }) } } }
      : workHandler(url, method, body);
    window.history.replaceState(null, "", "#work/task/t-b1");
    await render(<App />);
    expect(window.location.hash).toBe("#work/task/t-b1");
    const threads = calls.filter(call => call.url.includes("operator_chat/messages")).map(call => call.body.session_id);
    expect(threads.length).toBeGreaterThan(0);
    expect(new Set(threads)).toEqual(new Set([thread]));
  });

  it("selection", async () => {
    const navigated: { sub: string; replace?: boolean }[] = [];
    function Harness({ initial }: { initial: string }) {
      const [sub, setSub] = useState(initial);
      return (
        <WorkPage sub={sub} onNavigate={(next, replace) => {
          navigated.push({ sub: next, replace });
          const hash = next ? `#work/${next}` : "#work";
          if (replace) window.history.replaceState(null, "", hash);
          else window.location.hash = hash;
          setSub(next);
        }} />
      );
    }
    await render(<Harness initial="" />);
    const scroller = host.querySelector('[aria-label="工作台任务"]') as HTMLElement;
    scroller.scrollTop = 120;
    const link = [...host.querySelectorAll("a")].find((a) => a.textContent?.includes("Beta new"))!;
    await act(async () => { link.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
    await settle();
    expect(window.location.hash).toBe("#work/task/t-b1");
    expect(scroller.scrollTop).toBe(120);
    const seen = calls.filter((call) => call.url.includes("mark_seen"));
    expect(seen.map((call) => call.body)).toEqual([{ task_id: "t-b1", seq: 7 }]);
    expect(window.sessionStorage.getItem("looper.work.scroll")).toBe("120");
    expect(window.sessionStorage.getItem("looper.work.selection")).toBe("t-b1");

    act(() => root.unmount());
    root = createRoot(host);
    navigated.length = 0;
    await render(<Harness initial="task/t-b1" />);
    expect(host.querySelector('[aria-label="当前任务"] h1')!.textContent).toBe("Beta new");
    expect(host.querySelector('a[href="#tasks/t-b1"]')!.textContent).toBe("打开任务页面");
    expect(host.querySelector('a[href="#chat?target=planner-t-b1"]')).toBeNull();
    expect(host.querySelector('textarea[aria-label="消息"]')).not.toBeNull();
    expect(host.textContent).not.toContain("Talk to its Planner");
    expect((host.querySelector('[aria-label="工作台任务"]') as HTMLElement).scrollTop).toBe(120);

    act(() => root.unmount());
    root = createRoot(host);
    navigated.length = 0;
    window.history.replaceState(null, "", "#work");
    await render(<Harness initial="" />);
    expect(navigated).toContainEqual({ sub: "task/t-b1", replace: true });
  });

  it("accessibility", async () => {
    await render(<WorkPage sub="" onNavigate={() => {}} />);
    const open = host.querySelector('[aria-label="进行中任务"]')!;
    const row = [...open.querySelectorAll("a")].find((a) => a.textContent?.includes("Beta new")) as HTMLAnchorElement;
    const button = host.querySelector<HTMLButtonElement>('button[aria-label="新建会话"]')!;
    for (const el of [row, button]) {
      el.focus();
      expect(document.activeElement).toBe(el);
      expect(el.tabIndex).toBeGreaterThanOrEqual(0);
      expect(el.className).toContain("focus-visible:ring-ring");
    }
    expect(row.textContent).toContain("运行中");
    expect(row.textContent).toContain("未读");
    expect(row.querySelector('[aria-hidden="true"]')).not.toBeNull();
    button.focus();
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true }));
    });
    const dialog = host.querySelector('[role="dialog"]') as HTMLElement;
    expect(dialog).not.toBeNull();
    const name = dialog.getAttribute("aria-labelledby");
    expect(name).toBeTruthy();
    expect(host.querySelector(`#${name}`)!.textContent).toBe("查找任务");
  });

  it("caches task_conversations/get across task switches without flashing availability check", async () => {
    handler = (url, method, body) => {
      if (url.includes("task_conversations/get")) {
        return { status: 200, body: { status: "ok", result: { enabled: true, manager_answers: false } } };
      }
      return workHandler(url, method, body);
    };
    function Switcher() {
      const [sub, setSub] = useState("task/t-b1");
      return (
        <>
          <button type="button" onClick={() => setSub("task/t-a1")}>切换到 A</button>
          <WorkPage sub={sub} onNavigate={setSub} />
        </>
      );
    }
    await render(<Switcher />);
    expect(calls.filter(c => c.url.includes("task_conversations/get"))).toHaveLength(1);
    expect(host.textContent).not.toContain("正在检查对话可用性");

    const switchBtn = [...host.querySelectorAll("button")].find(b => b.textContent === "切换到 A")!;
    await act(async () => { switchBtn.click(); });
    // Even before async effects settle, switching tasks reuses the cached global mode without flashing.
    expect(host.textContent).not.toContain("正在检查对话可用性");
    await settle();
    expect(calls.filter(c => c.url.includes("task_conversations/get"))).toHaveLength(1);
    expect(host.querySelector('[aria-label="当前任务"] h1')?.textContent).toBe("Alpha wait");
  });

  it("loads WorkTaskManagerModel snapshot inside collapsible 执行模型 card and degrades silently on read failure", async () => {
    window.localStorage.setItem("looper.work.right-collapsed", "false");
    vi.stubGlobal("matchMedia", vi.fn(() => ({
      matches: true,
      media: "",
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })));
    let failProfile = false;
    handler = (url, method, body) => {
      if (url.includes("task_conversations/get")) {
        return { status: 200, body: { status: "ok", result: { enabled: true, manager_answers: true } } };
      }
      if (url.includes("operator_chat/messages")) {
        return { status: 200, body: { status: "ok", result: { messages: [], has_more: false, next_before: null, turn_state: "idle" } } };
      }
      if (url.includes("task_manager_profile_get")) {
        if (failProfile) return { status: 500, body: { status: "error", error: { code: "internal", message: "boom" } } };
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              task_id: body.task_id,
              override_profile_id: "profile-opus",
              effective: { profile_id: "profile-opus", model: "claude-opus", runtime: "claude_code", provider: "anthropic", effort: null },
              source: "task",
              choices: [
                { profile_id: "profile-opus", label: "Opus", model: "claude-opus", runtime: "claude_code" },
              ],
            },
          },
        };
      }
      return workHandler(url, method, body);
    };

    await render(<WorkPage sub="task/t-b1" onNavigate={() => {}} />);
    // Secondary detail cards default collapsed with summary pill in header.
    const modelCard = host.querySelector('section[data-work-section="detail-model"]')!;
    expect(modelCard).not.toBeNull();
    expect(modelCard.getAttribute("data-open")).toBe("false");
    expect(modelCard.textContent).toContain("claude-opus");
    expect(host.querySelector('section[data-work-section="detail-controls"]')?.getAttribute("data-open")).toBe("false");
    expect(host.querySelector('section[data-work-section="detail-requirement"]')?.getAttribute("data-open")).toBe("false");
    expect(host.querySelector('section[data-work-section="detail-changes"]')?.getAttribute("data-open")).toBe("false");
    expect(host.querySelector('section[data-work-section="detail-cost"]')?.getAttribute("data-open")).toBe("false");

    // Expanding 执行模型 reveals the full picker and persists to localStorage.
    await act(async () => {
      modelCard.querySelector<HTMLButtonElement>("button[aria-expanded]")!.click();
    });
    expect(window.localStorage.getItem("looper.work.section.detail-model")).toBe("true");
    const section = host.querySelector('[aria-label="Bot 模型"]');
    expect(section).not.toBeNull();
    expect(section?.textContent).toContain("claude-opus");

    // On profile fetch failure, WorkPage degrades silently without rendering an error alert.
    failProfile = true;
    act(() => root.unmount());
    root = createRoot(host);
    await render(<WorkPage sub="task/t-b1" onNavigate={() => {}} />);
    expect(host.querySelector('[aria-label="Bot 模型"]')).toBeNull();
    expect(host.textContent).not.toContain("boom");
  });

  it("parses project and embedded view sub-routes and maps internal hashes into Work", () => {
    expect(workProjectSub("p-beta")).toBe("project/p-beta");
    expect(workProjectSub("p-beta", "knowledge")).toBe("project/p-beta/knowledge");
    expect(workViewSub("tasks")).toBe("view/tasks");
    expect(workViewSub("tasks", "", "project=p-beta")).toBe("view/tasks?project=p-beta");
    expect(workViewSub("tasks", "t-b1", "tab=pipeline&step=w1")).toBe("view/tasks/t-b1?tab=pipeline&step=w1");

    expect(workSelection("project/p-beta")).toEqual({ kind: "project", projectId: "p-beta", projectSub: "p-beta" });
    expect(workSelection("project/p-beta/schedules/s-1")).toEqual({ kind: "project", projectId: "p-beta", projectSub: "p-beta/schedules/s-1" });
    expect(workSelection("view/tasks?project=p-beta")).toEqual({ kind: "view", page: "tasks", sub: "", query: "project=p-beta" });
    expect(workSelection("view/tasks/t-b1?tab=pipeline&step=w1")).toEqual({ kind: "view", page: "tasks", sub: "t-b1", query: "tab=pipeline&step=w1" });
    expect(workSelection("view/ledger?status=done")).toEqual({ kind: "view", page: "ledger", sub: "", query: "status=done" });
    expect(workSelection("view/schedules/s-1")).toEqual({ kind: "view", page: "schedules", sub: "s-1", query: "" });
    expect(workSelection("view/history/worker-1?task=t-b1")).toEqual({ kind: "view", page: "history", sub: "worker-1", query: "task=t-b1" });

    expect(workSubFromHash("#projects/p-beta/knowledge")).toBe("project/p-beta/knowledge");
    expect(workSubFromHash("#tasks/t-b1")).toBe("task/t-b1");
    expect(workSubFromHash("#tasks")).toBe("view/tasks");
    expect(workSubFromHash("#tasks?project=p-beta")).toBe("view/tasks?project=p-beta");
    expect(workSubFromHash("#tasks/t-b1?tab=pipeline&step=w1")).toBe("view/tasks/t-b1?tab=pipeline&step=w1");
    expect(workSubFromHash("#schedules/s-1")).toBe("view/schedules/s-1");
    expect(workSubFromHash("#ledger?item=L-1")).toBe("view/ledger?item=L-1");
    expect(workSubFromHash("#gates?state=open")).toBe("view/gates?state=open");
    expect(workSubFromHash("#history/worker-1?task=t-b1")).toBe("view/history/worker-1?task=t-b1");
    expect(workSubFromHash("#settings/providers")).toBeNull();
    expect(workSubFromHash("#employee")).toBeNull();
    expect(workSubFromHash("#work/task/t-b1")).toBe("task/t-b1");
    expect(workSubFromHash("#dashboard")).toBe("view/dashboard");
    expect(workSubFromHash("#messages?collection=all")).toBe("view/messages?collection=all");
    expect(workSubFromHash("#memory/c-1")).toBe("view/memory/c-1");
    expect(workSubFromHash("#intents")).toBe("view/intents");
    expect(workSubFromHash("#unknown-route")).toBeNull();
    expect(workSubFromHash("https://example.com")).toBeNull();
  });

  it("opens ProjectPage in-place while expanding project task tree, intercepts all internal links, and keeps WorkList mounted", async () => {
    vi.mocked(fetchTasks).mockResolvedValue({
      tasks: [
        {
          task_id: "t-b1", name: "Beta new", requirement: "Beta new", goal_id: "g-1", status: "running",
          group: "in_progress", phase: "executing", planner_id: null, correlation_id: "c-1",
          created_at: "2026-11-24T01:00:00Z", completed_at: null, project_id: "p-beta", project_name: "Beta",
          work_dir: "", schedule_id: null, schedule_name: null, continues_schedule_session: false,
        },
      ],
      next_before: null,
      counts: {},
      hidden_scheduled: 0,
    });
    window.history.replaceState(null, "", "#work/manager");
    await render(<App />);

    const workListBefore = host.querySelector("[data-work-list-pane]")!;
    expect(workListBefore).not.toBeNull();

    // Clicking project Beta expands its task tree AND renders ProjectPage in-place inside Work.
    const projLink = workListBefore.querySelector<HTMLAnchorElement>('a[href="#work/project/p-beta"]')!;
    await act(async () => { projLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();

    expect(window.location.hash).toBe("#work/project/p-beta");
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);
    expect(workListBefore.querySelector('[role="group"][aria-label="Beta 的任务"] a[href="#work/task/t-b1"]')).not.toBeNull();
    expect(host.querySelector('[data-mock-page="project"]')?.getAttribute("data-sub")).toBe("p-beta");
    expect(window.sessionStorage.getItem("looper.work.selection")).toBe("project/p-beta");

    // Switching ProjectPage tab stays inside #work/project/p-beta/knowledge.
    const knowledgeBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Knowledge tab")!;
    await act(async () => { knowledgeBtn.click(); });
    await settle();
    expect(window.location.hash).toBe("#work/project/p-beta/knowledge");
    expect(host.querySelector('[data-mock-page="project"]')?.getAttribute("data-sub")).toBe("p-beta/knowledge");
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Clicking internal links inside ProjectPage stays inside #work/...
    const clickAnchor = async (href: string) => {
      const a = host.querySelector<HTMLAnchorElement>(`[data-work-embedded] a[href="${href}"]`)!;
      expect(a).not.toBeNull();
      await act(async () => {
        const notCancelled = a.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
        if (notCancelled && window.location.hash !== href) {
          window.location.hash = href;
        }
        window.dispatchEvent(new Event("hashchange"));
      });
      await settle();
    };

    await clickAnchor("#tasks?project=p-beta");
    expect(window.location.hash).toBe("#work/view/tasks?project=p-beta");
    expect(host.querySelector('[data-mock-page="tasks"]')?.getAttribute("data-query")).toBe("project=p-beta");
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Clicking a link whose own handler calls stopPropagation() (e.g. ScheduledBadge / FailedChecksLine) is still caught in capture phase.
    await clickAnchor("#schedules/s-1");
    expect(window.location.hash).toBe("#work/view/schedules/s-1");
    expect(host.querySelector('[data-mock-page="schedules"]')?.getAttribute("data-sub")).toBe("s-1");
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Clicking #projects/p-beta inside embedded Schedules returns to #work/project/p-beta.
    await clickAnchor("#projects/p-beta");
    expect(window.location.hash).toBe("#work/project/p-beta");

    // Clicking #tasks/t-b1?tab=pipeline&step=w1 opens embedded TasksPage with sub carrying query and 1-click return button.
    await clickAnchor("#tasks/t-b1?tab=pipeline&step=w1");
    expect(window.location.hash).toBe("#work/view/tasks/t-b1?tab=pipeline&step=w1");
    expect(host.querySelector('[data-mock-page="tasks"]')?.getAttribute("data-sub")).toBe("t-b1?tab=pipeline&step=w1");
    const backBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("返回任务对话"))!;
    expect(backBtn).not.toBeNull();

    // Clicking "← 返回任务对话" returns to #work/task/t-b1.
    await act(async () => { backBtn.click(); });
    await settle();
    expect(window.location.hash).toBe("#work/task/t-b1");
    expect(host.querySelector('[aria-label="当前任务"] h1')?.textContent).toBe("Beta new");

    // Clicking "打开任务页面" opens embedded TasksPage at #work/view/tasks/t-b1 instead of escaping #work.
    const openTaskPageLink = host.querySelector<HTMLAnchorElement>('a[href="#tasks/t-b1"]')!;
    await act(async () => { openTaskPageLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();
    expect(window.location.hash).toBe("#work/view/tasks/t-b1");
    expect(host.querySelector('[data-mock-page="tasks"]')?.getAttribute("data-sub")).toBe("t-b1");
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Clicking child task in the expanded project tree switches back to #work/task/t-b1 in-place.
    const treeTaskLink = workListBefore.querySelector<HTMLAnchorElement>('[role="group"][aria-label="Beta 的任务"] a[href="#work/task/t-b1"]')!;
    await act(async () => { treeTaskLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();
    expect(window.location.hash).toBe("#work/task/t-b1");
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Check remaining embedded view links (#ledger, #gates, #history, #settings) via ProjectPage.
    await act(async () => { projLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();
    await clickAnchor("#ledger?status=open");
    expect(window.location.hash).toBe("#work/view/ledger?status=open");
    expect(host.querySelector('[data-mock-page="ledger"]')?.getAttribute("data-query")).toBe("status=open");

    await act(async () => { projLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();
    await clickAnchor("#gates?state=open");
    expect(window.location.hash).toBe("#work/view/gates?state=open");
    expect(host.querySelector('[data-mock-page="gates"]')?.getAttribute("data-query")).toBe("state=open");

    await act(async () => { projLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();
    await clickAnchor("#history/worker-1?task=t-b1");
    expect(window.location.hash).toBe("#work/view/history/worker-1?task=t-b1");
    expect(host.querySelector('[data-mock-page="history"]')?.getAttribute("data-sub")).toBe("worker-1");
    expect(host.querySelector('[data-mock-page="history"]')?.getAttribute("data-query")).toBe("task=t-b1");

    await act(async () => { projLink.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
    await settle();
    await clickAnchor("#settings/providers");
    expect(window.location.hash).toBe("#settings/providers");
    expect(host.querySelector('[data-mock-page="settings"]')?.getAttribute("data-sub")).toBe("providers");
    expect(host.querySelector("[data-work-list-pane]")).toBeNull();
  });

  it("renders messages, memory, and intents in-place inside Work without unmounting WorkList, and shows draft archive/delete in task header", async () => {
    window.history.replaceState(null, "", "#work/view/messages?collection=all");
    await render(<App />);
    const workListBefore = host.querySelector("[data-work-list-pane]")!;
    expect(host.querySelector('[data-mock-page="messages"]')?.getAttribute("data-query")).toBe("collection=all");

    // Click 记忆 inside the More menu -> stays in #work/view/memory with same WorkList.
    const moreTrigger = host.querySelector<HTMLButtonElement>("[data-work-more-trigger]")!;
    await act(async () => { moreTrigger.click(); });
    const memItem = host.querySelector<HTMLButtonElement>('[data-work-more-item="memory"]')!;
    await act(async () => { memItem.click(); });
    await settle();
    expect(window.location.hash).toBe("#work/view/memory");
    expect(host.querySelector('[data-mock-page="memory"]')).not.toBeNull();
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Click 查看全部门禁 in WorkUserGates -> stays in #work/view/gates with same WorkList.
    const allGatesBtn = workListBefore.querySelector<HTMLButtonElement>('button[aria-label="查看全部门禁"]')!;
    await act(async () => { allGatesBtn.click(); });
    await settle();
    expect(window.location.hash).toBe("#work/view/gates");
    expect(host.querySelector('[data-mock-page="gates"]')).not.toBeNull();
    expect(host.querySelector("[data-work-list-pane]")).toBe(workListBefore);

    // Unstarted draft task shows 未启动草稿 badge + 归档 + 删除草稿 directly in task center header.
    const draftDetail = { ...OPEN[0], task_id: "t-draft", title: "My draft", status: "draft", group: "ready" };
    handler = (url, method, body) => {
      if (url.includes("tasks/detail") && body.task_id === "t-draft") {
        return { status: 200, body: { status: "ok", result: draftDetail } };
      }
      if (url.includes("tasks/delete")) {
        return { status: 200, body: { status: "ok", result: { deleted: true } } };
      }
      return workHandler(url, method, body);
    };
    window.history.replaceState(null, "", "#work/task/t-draft");
    await act(async () => { window.dispatchEvent(new Event("hashchange")); });
    await settle();

    const taskHeader = host.querySelector('header[aria-label="当前任务"]')!;
    expect(taskHeader.textContent).toContain("未启动草稿");
    expect([...taskHeader.querySelectorAll("button")].some((b) => b.textContent?.includes("归档"))).toBe(true);
    const deleteDraftBtn = [...taskHeader.querySelectorAll("button")].find((b) => b.textContent?.includes("删除草稿"))!;
    expect(deleteDraftBtn).not.toBeNull();
    await act(async () => { deleteDraftBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("tasks/delete") && c.body.task_id === "t-draft")).toBe(true);
    expect(window.location.hash).toBe("#work/manager");
  });

  it("switches WorkTopTabs, Sidebar, WorkList, and task header between pure English and pure Chinese via LocaleSwitcher", async () => {
    vi.mocked(useLedger).mockReturnValue({
      enabled: true, count: 2, stale: false, error: null, revision: 0, refresh: vi.fn(), changed: vi.fn(),
    });
    vi.mocked(intentsSettingsGet).mockResolvedValue({ enabled: true, subscriptions: [] });
    window.localStorage.setItem("looper.sidebar.collapsed", "false");
    window.history.replaceState(null, "", "#work/manager");
    await render(<App />);

    // Default unset locale renders Chinese tabs and WorkList copy.
    expect(host.querySelector('[role="tablist"][aria-label="工作台视图"]')?.textContent).toContain("会话");
    expect(host.textContent).toContain("前台协同");

    // Click EN in Sidebar LocaleSwitcher -> switches everything to pure English and persists looper.locale.
    const enBtn = host.querySelector<HTMLButtonElement>('button[data-locale-option="en"]')!;
    await act(async () => { enBtn.click(); });
    await settle();
    expect(window.localStorage.getItem("looper.locale")).toBe("en");

    const enTablist = host.querySelector('[role="tablist"][aria-label="Work views"]')!;
    expect(enTablist).not.toBeNull();
    const enTabLabels = [...enTablist.querySelectorAll<HTMLButtonElement>('[role="tab"]')].map((b) =>
      b.textContent?.replace(/\d+$/, "").trim(),
    );
    expect(enTabLabels).toEqual(["Sessions", "Work Items", "Automations", "Overview", "Tasks"]);
    expect(host.querySelector("[data-work-more-trigger]")?.textContent).toContain("More");
    expect(host.textContent).toContain("Collaboration");
    expect(host.textContent).toContain("Background");
    expect(host.textContent).toContain("Background tasks");
    expect(host.querySelector('aside[aria-label="Navigation"] nav button')?.textContent?.trim()).toBe("Work");

    // Click 中文 in Sidebar LocaleSwitcher -> switches back to pure Chinese and persists looper.locale.
    const zhBtn = host.querySelector<HTMLButtonElement>('button[data-locale-option="zh"]')!;
    await act(async () => { zhBtn.click(); });
    await settle();
    expect(window.localStorage.getItem("looper.locale")).toBe("zh");
    expect(host.querySelector('[role="tablist"][aria-label="工作台视图"]')).not.toBeNull();
    expect(host.textContent).toContain("前台协同");
    expect(host.querySelector('aside[aria-label="Navigation"] nav button')?.textContent?.trim()).toBe("工作台");
  });

  it("supports one-click archive from manager header (named op session and generic session) and stopped task center header", async () => {
    const namedSessionId = "op-0123456789abcdef0123456789abcdef";
    const fallbackSessionId = "web-session-2";
    const stoppedDetail = { ...OPEN[0], task_id: "t-stop", title: "Stopped deploy", status: "stopped", group: "attention" };

    handler = (url, method, body) => {
      if (url.includes("/managers/list")) {
        return { status: 200, body: { status: "ok", result: { max_enabled: 4, managers: [{ id: "manager", name: "管家", enabled: true }] } } };
      }
      if (url.includes("/operator_chat/targets")) {
        return { status: 200, body: { status: "ok", result: { targets: [] } } };
      }
      if (url.includes("/operator_chat/sessions")) {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              sessions: [
                { session_id: namedSessionId, client: null, channel: "web", message_count: 3, last_content: "Named op", last_message_at: "2026-12-15T10:00:00Z" },
                { session_id: fallbackSessionId, client: null, channel: "web", message_count: 1, last_content: "Second chat", last_message_at: "2026-12-15T09:00:00Z" },
              ],
            },
          },
        };
      }
      if (url.includes("/manager_sessions/list")) {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              sessions: [
                { key: "k1", kind: "operator", name: "Named op", session_id: namedSessionId, state: "active" },
              ],
            },
          },
        };
      }
      if (url.includes("tasks/detail") && body.task_id === "t-stop") {
        return { status: 200, body: { status: "ok", result: stoppedDetail } };
      }
      return workHandler(url, method, body);
    };

    // 1. Named op-<32hex> manager session archives via /api/v1/manager_sessions/archive and switches to next active session.
    window.history.replaceState(null, "", `#work/manager/session/${namedSessionId}`);
    await render(<App />);

    const archiveSessionBtn = host.querySelector<HTMLButtonElement>('button[aria-label="归档会话"]')!;
    expect(archiveSessionBtn).not.toBeNull();
    await act(async () => { archiveSessionBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/api/v1/manager_sessions/archive") && c.body.session_id === namedSessionId)).toBe(true);
    expect(window.location.hash).toBe(`#work/manager/session/${fallbackSessionId}`);

    // 2. Non-op session archives via /api/v1/operator_chat/update_session with state="archived".
    calls.length = 0;
    const archiveSecondBtn = host.querySelector<HTMLButtonElement>('button[aria-label="归档会话"]')!;
    expect(archiveSecondBtn).not.toBeNull();
    await act(async () => { archiveSecondBtn.click(); });
    await settle();
    expect(
      calls.some((c) => c.url.includes("/api/v1/operator_chat/update_session") && c.body.session_id === fallbackSessionId && c.body.state === "archived"),
    ).toBe(true);

    // 3. Stopped task shows Archive and Delete directly in task center header and calls /api/v1/tasks/archive.
    calls.length = 0;
    window.history.replaceState(null, "", "#work/task/t-stop");
    await act(async () => { window.dispatchEvent(new Event("hashchange")); });
    await settle();

    const taskHeader = host.querySelector('header[aria-label="当前任务"]')!;
    const archiveTaskBtn = [...taskHeader.querySelectorAll("button")].find((b) => b.textContent?.includes("归档"))!;
    expect(archiveTaskBtn).not.toBeNull();
    expect([...taskHeader.querySelectorAll("button")].some((b) => b.textContent?.includes("删除"))).toBe(true);
    await act(async () => { archiveTaskBtn.click(); });
    await settle();
    expect(calls.some((c) => c.url.includes("/api/v1/tasks/archive") && c.body.task_id === "t-stop")).toBe(true);
    expect(window.location.hash).toBe("#work/manager");
  });

  it("navigates to standalone L1 Digital Employee Hub at #employee from Sidebar and hides WorkList and WorkTopTabs", async () => {
    window.localStorage.setItem("looper.sidebar.collapsed", "false");
    window.history.replaceState(null, "", "#work/manager");
    await render(<App />);

    const workListBefore = host.querySelector("[data-work-list-pane]")!;
    expect(workListBefore).not.toBeNull();
    expect(host.querySelector('[role="tablist"][aria-label="工作台视图"]')).not.toBeNull();

    const employeeBtn = host.querySelector<HTMLButtonElement>("button[data-sidebar-employee-hub]")!;
    expect(employeeBtn).not.toBeNull();
    await act(async () => {
      employeeBtn.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await settle();

    expect(window.location.hash).toBe("#employee");
    expect(host.querySelector('[data-mock-page="employee"]')?.textContent).toContain("Embedded Digital Employee Hub");
    expect(host.querySelector("[data-work-list-pane]")).toBeNull();
    expect(host.querySelector('[role="tablist"][aria-label="工作台视图"]')).toBeNull();
    expect(host.querySelector('header[aria-label="工作台内嵌视图"]')).toBeNull();
  });

  it("shows Front-Desk Secretary role badge, header chat switcher, 1-click return button, and hides archive for back-office employees", async () => {
    handler = (url, method, body) => {
      if (url.includes("/api/v1/managers/list")) {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              max_enabled: 4,
              managers: [
                { id: "manager", name: "管家", enabled: true, state: { running: true, busy: false, healthy: true, sync: "ok" } },
                { id: "manager-ops", name: "运维专家", enabled: true, state: { running: true, busy: false, healthy: true, sync: "ok" } },
              ],
            },
          },
        };
      }
      return workHandler(url, method, body);
    };

    window.history.replaceState(null, "", "#work/manager");
    await render(<App />);

    const header = host.querySelector('header[aria-label="当前任务"]')!;
    expect(header.querySelector("h1")?.textContent).toBe("秘书");
    expect(header.querySelector('[data-work-manager-role="secretary"]')?.textContent).toBe("协调者");
    expect(header.querySelector("[data-return-to-secretary]")).toBeNull();

    const switcher = header.querySelector<HTMLSelectElement>("[data-work-manager-switcher]")!;
    expect(switcher).not.toBeNull();
    expect(switcher.value).toBe("manager");
    expect([...switcher.options].map((o) => [o.value, o.textContent])).toEqual([
      ["manager", "秘书"],
      ["manager-ops", "运维专家"],
    ]);

    // Switch to peer Bot via header switcher
    await act(async () => {
      switcher.value = "manager-ops";
      switcher.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await settle();

    expect(window.location.hash).toBe("#work/manager/manager-ops");
    const opsHeader = host.querySelector('header[aria-label="当前任务"]')!;
    expect(opsHeader.querySelector("h1")?.textContent).toBe("运维专家");
    expect(opsHeader.querySelector('[data-work-manager-role="backoffice"]')?.textContent).toBe("Bot");
    expect(opsHeader.querySelector('button[aria-label="归档会话"]')).toBeNull();

    // 1-click return to default Secretary Bot
    const returnBtn = opsHeader.querySelector<HTMLButtonElement>("[data-return-to-secretary]")!;
    expect(returnBtn).not.toBeNull();
    expect(returnBtn.textContent).toContain("返回秘书");
    await act(async () => { returnBtn.click(); });
    await settle();

    expect(window.location.hash).toBe("#work/manager");
    expect(host.querySelector('header[aria-label="当前任务"] [data-work-manager-role="secretary"]')).not.toBeNull();
  });

  it("never calls live_workers/list on manager or planner tasks, and renders Live Workers strip, review toggle, and LiveWorkerPanel for employee-mode tasks while hiding empty steps", async () => {
    window.localStorage.setItem("looper.work.right-collapsed", "false");
    let reviewEnabled = false;
    let failWorkersOnce = false;
    const workers = [
      {
        dispatch_id: "dsp-be-1",
        task_id: "t-emp",
        manager_id: "manager-core",
        seat_key: "backend@w1",
        role_kind: "work",
        role_key: "backend",
        role_charter: "API service",
        title: "Build API",
        state: "working",
        transport_mode: "duplex_chat",
        worktree_mode: "worktree",
        work_dir: "/repo/beta",
        owned_paths: ["src/api/"],
        turn_count: 2,
        cached_input_tokens: 4000,
        total_input_tokens: 5000,
        cache_hit_ratio: 0.8,
        review_mode: "on_demand",
        review_verdict: null,
        last_reviewed_sha: null,
        fast_fix_rounds: 0,
        last_outcome: null,
        last_summary: "Implemented handler.",
        files_modified: ["src/api/handler.py"],
        keep_open: true,
        idle_expires_at: null,
        created_at: "2026-12-18T04:00:00Z",
        updated_at: "2026-12-18T04:05:00Z",
        ended_at: null,
      },
      {
        dispatch_id: "dsp-fe-1",
        task_id: "t-emp",
        manager_id: "manager-core",
        seat_key: "frontend@w2",
        role_kind: "work",
        role_key: "frontend",
        role_charter: "UI panel",
        title: "Build UI",
        state: "idle",
        transport_mode: "duplex_chat",
        worktree_mode: "worktree",
        work_dir: "/repo/beta",
        owned_paths: ["web/src/"],
        turn_count: 1,
        cached_input_tokens: 0,
        total_input_tokens: 0,
        cache_hit_ratio: 0,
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
        updated_at: "2026-12-18T04:05:00Z",
        ended_at: null,
      },
    ];

    handler = (url, method, body) => {
      if (url.includes("tasks/detail") && body.task_id === "t-emp") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              task_id: "t-emp",
              title: "Employee Live Task",
              name: "Employee Live Task",
              requirement: "Ship live workers",
              status: "running",
              group: "in_progress",
              phase: "executing",
              project_id: "p-beta",
              project_name: "Beta",
              work_dir: "/repo/beta",
              coordinator_mode: "employee",
              steps: [],
              gates: [],
              roles: [],
              agents: null,
              builtin_role_stats: {
                worker: { runs: 0, cost_usd: 0 },
                reviewer: { runs: 0, cost_usd: 0 },
              },
              created_at: "2026-12-18T04:00:00Z",
              updated_at: "2026-12-18T04:05:00Z",
              completed_at: null,
              attempt_ended_at: null,
              config: {},
              origin_channel_id: "web",
              result_summary: null,
              error: null,
              fail_kind: null,
              task_budget_usd: null,
              own_budget_usd: null,
              goal_id: "g-emp",
              planner_id: null,
              correlation_id: "c-emp",
              schedule_id: null,
              schedule_name: null,
              continues_schedule_session: false,
            },
          },
        };
      }
      if (url.includes("/api/v1/live_workers/list")) {
        if (failWorkersOnce) {
          failWorkersOnce = false;
          return {
            status: 503,
            body: { status: "error", error: { code: "unavailable", message: "Live workers unavailable" } },
          };
        }
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              task_id: "t-emp",
              coordinator_mode: "employee",
              coordinator_session_key: "task:web:t-emp",
              review_enabled: reviewEnabled,
              global_review_enabled: false,
              task_review_override: reviewEnabled ? true : null,
              workers,
            },
          },
        };
      }
      if (url.includes("/api/v1/live_workers/set_review")) {
        reviewEnabled = Boolean(body.enabled);
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              task_id: "t-emp",
              review_enabled: reviewEnabled,
              global_review_enabled: Boolean(body.apply_globally) ? reviewEnabled : false,
              task_review_override: Boolean(body.apply_globally) ? null : reviewEnabled,
              reviewer_dispatch_id: reviewEnabled ? "dsp-rev-1" : null,
            },
          },
        };
      }
      if (url.includes("/api/v1/live_workers/read")) {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              worker: workers[0],
              events: [],
              room_messages: [],
            },
          },
        };
      }
      return workHandler(url, method, body);
    };

    // 1. On #work/manager, ZERO live_workers calls fire.
    window.history.replaceState(null, "", "#work/manager");
    await render(<App />);
    expect(calls.some((c) => c.url.includes("/api/v1/live_workers/"))).toBe(false);

    // 2. Navigate to employee-mode task #work/task/t-emp.
    window.history.replaceState(null, "", "#work/task/t-emp");
    const onNavigate = vi.fn();
    await render(<WorkPage sub="task/t-emp" onNavigate={onNavigate} />);
    await settle();

    expect(calls.some((c) => c.url.includes("/api/v1/live_workers/list") && c.body.task_id === "t-emp")).toBe(true);
    const traceLink = host.querySelector<HTMLAnchorElement>("[data-work-trace-link]");
    expect(traceLink).not.toBeNull();
    expect(traceLink?.getAttribute("href")).toBe("#tasks/t-emp?tab=run-tree");
    expect(traceLink?.textContent).toContain("追踪");
    await act(async () => {
      traceLink?.click();
    });
    expect(onNavigate).toHaveBeenCalledWith("view/tasks/t-emp?tab=run-tree");
    const strip = host.querySelector("[data-live-workers-strip]")!;
    expect(strip).not.toBeNull();
    expect(strip.querySelector('[data-live-worker-pill="backend@w1"]')?.textContent).toContain("工作中");
    expect(strip.querySelector("[data-live-worker-review-toggle]")?.textContent).toContain("自动跟审: 关");
    expect(strip.querySelector("[data-release-idle-workers]")?.textContent).toContain("释放空闲 (1)");

    // Empty legacy Steps DAG section is hidden for employee-mode tasks with 0 steps (positive control: User Gates is still rendered).
    let detailsAside = host.querySelector('aside[aria-label="任务详情"]');
    if (!detailsAside) {
      const openDetailBtn = host.querySelector<HTMLButtonElement>('button[aria-label="展开任务详情"]');
      expect(openDetailBtn).not.toBeNull();
      await act(async () => { openDetailBtn?.click(); });
      await settle();
      detailsAside = host.querySelector('aside[aria-label="任务详情"]');
    }
    expect(detailsAside).not.toBeNull();
    expect(detailsAside?.querySelector('section[aria-label="审批关卡"]')).not.toBeNull();
    expect(detailsAside?.querySelector('section[aria-label="执行步骤"]')).toBeNull();

    // Toggling review calls /api/v1/live_workers/set_review.
    const reviewBtn = strip.querySelector<HTMLButtonElement>("[data-live-worker-review-toggle]")!;
    await act(async () => { reviewBtn.click(); });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url.includes("/api/v1/live_workers/set_review")
          && c.body.task_id === "t-emp"
          && c.body.enabled === true,
      ),
    ).toBe(true);
    expect(strip.querySelector("[data-live-worker-review-toggle]")?.textContent).toContain("自动跟审: 异步开");

    // Clicking backend@w1 opens LiveWorkerPanel with strictly 1 review toggle and 1 back button (no duplicates).
    const seatPill = strip.querySelector<HTMLButtonElement>('[data-live-worker-pill="backend@w1"]')!;
    await act(async () => { seatPill.click(); });
    await settle();
    expect(host.querySelector('[data-live-worker-panel="dsp-be-1"]')).not.toBeNull();
    expect(host.querySelectorAll("[data-live-worker-review-toggle]")).toHaveLength(1);
    expect(host.querySelectorAll("[data-live-worker-back-thread]")).toHaveLength(1);
    expect(host.querySelector('button[aria-label="返回主对话"]')).toBeNull();

    // Error banner on live_workers/list failure exposes an actionable Retry button.
    failWorkersOnce = true;
    const prevListCount = calls.filter((c) => c.url.includes("/api/v1/live_workers/list")).length;
    await act(async () => { reviewBtn.click(); });
    await settle();
    const errBanner = host.querySelector("[data-live-workers-error]");
    expect(errBanner?.textContent).toContain("Live workers unavailable");
    const retryBtn = host.querySelector<HTMLButtonElement>("[data-live-workers-retry]")!;
    expect(retryBtn).not.toBeNull();
    await act(async () => { retryBtn.click(); });
    await settle();
    expect(calls.filter((c) => c.url.includes("/api/v1/live_workers/list")).length).toBeGreaterThan(prevListCount + 1);
    expect(host.querySelector("[data-live-workers-error]")).toBeNull();
  });

  it("shows one-click Trace link in Workbench header for employee tasks even before any Live Workers spawn", async () => {
    handler = (url, method, body) => {
      if (url.includes("tasks/detail") && body.task_id === "t-emp-empty") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              task_id: "t-emp-empty",
              title: "Employee Starting Task",
              name: "Employee Starting Task",
              requirement: "Analyze repo",
              status: "running",
              group: "in_progress",
              phase: "executing",
              project_id: "p-beta",
              project_name: "Beta",
              work_dir: "/repo/beta",
              coordinator_mode: "employee",
              steps: [],
              gates: [],
              roles: [],
              agents: null,
              builtin_role_stats: { worker: { runs: 0, cost_usd: 0 }, reviewer: { runs: 0, cost_usd: 0 } },
              created_at: "2026-12-18T04:00:00Z",
              updated_at: "2026-12-18T04:05:00Z",
              completed_at: null,
              attempt_ended_at: null,
              config: {},
              origin_channel_id: "web",
              result_summary: null,
              error: null,
              fail_kind: null,
              task_budget_usd: null,
              own_budget_usd: null,
              goal_id: "g-emp-empty",
              planner_id: null,
              correlation_id: "c-emp-empty",
              schedule_id: null,
              schedule_name: null,
              continues_schedule_session: false,
            },
          },
        };
      }
      if (url.includes("/api/v1/live_workers/list") && body.task_id === "t-emp-empty") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              task_id: "t-emp-empty",
              coordinator_mode: "employee",
              coordinator_session_key: "task:web:t-emp-empty",
              workers: [],
              review_enabled: false,
              global_review_enabled: false,
              task_review_override: null,
            },
          },
        };
      }
      return workHandler(url, method, body);
    };

    const onNavigate = vi.fn();
    window.history.replaceState(null, "", "#work/task/t-emp-empty");
    await render(<WorkPage sub="task/t-emp-empty" onNavigate={onNavigate} />);
    await settle();

    const traceLink = host.querySelector<HTMLAnchorElement>("[data-work-trace-link]");
    expect(traceLink).not.toBeNull();
    expect(traceLink?.getAttribute("href")).toBe("#tasks/t-emp-empty?tab=run-tree");
    await act(async () => {
      traceLink?.click();
    });
    expect(onNavigate).toHaveBeenCalledWith("view/tasks/t-emp-empty?tab=run-tree");
  });
});

