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
import type { WorkTask } from "@/lib/work";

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
vi.mock("@/pages/gates", () => ({ GatesPage: () => null }));
vi.mock("@/pages/schedules", () => ({ SchedulesPage: () => null }));
vi.mock("@/pages/message-stream", () => ({ MessageStreamPage: () => null }));
vi.mock("@/pages/intents", () => ({ IntentsPage: () => null }));
vi.mock("@/pages/memory", () => ({ MemoryPage: () => null }));
vi.mock("@/pages/ledger", () => ({ LedgerPage: () => null }));
vi.mock("@/pages/settings", () => ({ SettingsPage: () => null }));
vi.mock("@/pages/project", () => ({ ProjectPage: () => null }));
vi.mock("@/pages/agent-history", () => ({
  AgentHistoryPage: () => null,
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
      expect(labels.slice(0, 3)).toEqual(["Work 工作台", "User Gates", "Dashboard"]);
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
    const section = host.querySelector('[aria-label="数字员工模型"]');
    expect(section).not.toBeNull();
    expect(section?.textContent).toContain("claude-opus");

    // On profile fetch failure, WorkPage degrades silently without rendering an error alert.
    failProfile = true;
    act(() => root.unmount());
    root = createRoot(host);
    await render(<WorkPage sub="task/t-b1" onNavigate={() => {}} />);
    expect(host.querySelector('[aria-label="数字员工模型"]')).toBeNull();
    expect(host.textContent).not.toContain("boom");
  });
});

