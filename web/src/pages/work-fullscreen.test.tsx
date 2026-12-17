// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "@/App";
import { WorkPage } from "@/pages/work";
import { fetchGates, fetchOverview, fetchProjectsList, fetchTasks, type TaskDetail } from "@/lib/api";
import { intentsSettingsGet } from "@/lib/api-leads";
import { attentionSettingsGet, fetchAttention } from "@/lib/api-attention";
import { useLedger } from "@/lib/use-ledger";
import { useProjects } from "@/lib/use-projects";
import { clearWorkComposerMemory } from "@/components/work-conversation";

vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  fetchGates: vi.fn(),
  fetchProjectsList: vi.fn(),
  fetchOverview: vi.fn(),
  fetchTasks: vi.fn(),
}));
vi.mock("@/lib/api-leads", () => ({ intentsSettingsGet: vi.fn() }));
vi.mock("@/lib/api-attention", async (original) => ({
  ...await original<typeof import("@/lib/api-attention")>(),
  attentionSettingsGet: vi.fn(),
  fetchAttention: vi.fn(),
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
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeTask(partial: Partial<TaskDetail> = {}): TaskDetail {
  return {
    task_id: "t-1",
    title: "Refactor checkout",
    project_id: "p-1",
    project_name: "Shop",
    status: "running",
    phase: "executing",
    group: "in_progress",
    created_at: "2026-12-01T00:00:00Z",
    steps: [],
    gates: [],
    waits: [],
    progress: [{ now: "Running unit tests", done: "Updated module", next: "", risks: "", eta: "", created_at: "2026-12-01T00:01:00Z" }],
    ...partial,
  } as TaskDetail;
}

const MESSAGES = Array.from({ length: 12 }, (_, i) => ({
  message_id: `m-${i}`,
  role: i % 2 === 0 ? "user" : "assistant",
  content: `Message line ${i}`,
  created_at: `2026-12-01T00:0${i % 10}:00Z`,
}));

let currentTask: TaskDetail;
let host: HTMLDivElement;
let root: Root;

function installFullscreenApi(mode: "grants" | "refuses") {
  const state = { activeEl: null as Element | null };
  const setActive = (el: Element | null) => {
    state.activeEl = el;
    document.dispatchEvent(new Event("fullscreenchange"));
  };
  Object.defineProperty(document, "fullscreenEnabled", { configurable: true, get: () => true });
  Object.defineProperty(document, "fullscreenElement", { configurable: true, get: () => state.activeEl });
  const exitFullscreen = vi.fn(async () => { setActive(null); });
  Object.defineProperty(document, "exitFullscreen", { configurable: true, value: exitFullscreen });
  const requestFullscreen = vi.fn(async function (this: Element) {
    if (mode === "refuses") throw new TypeError("Permissions check failed");
    setActive(this);
  });
  Object.defineProperty(HTMLElement.prototype, "requestFullscreen", {
    configurable: true,
    value: requestFullscreen,
  });
  const leaveViaBrowser = () => { setActive(null); };
  return { requestFullscreen, exitFullscreen, leaveViaBrowser };
}

async function settle() {
  for (let i = 0; i < 8; i += 1) {
    await act(async () => { await Promise.resolve(); });
  }
}

async function render(node: ReactNode) {
  await act(async () => { root.render(node); });
  await settle();
}

function setTextareaValue(el: HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
  setter.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(() => {
  currentTask = makeTask();
  clearWorkComposerMemory();
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "#work/task/t-1");
  window.innerWidth = 1440;
  window.innerHeight = 900;
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(1200);

  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    let result: unknown = {};
    if (url.includes("task_conversations/get")) result = { enabled: true, manager_answers: false };
    else if (url.includes("tasks/work_list")) result = { items: [currentTask], schedules: [], next_cursor: null };
    else if (url.includes("tasks/detail")) result = currentTask;
    else if (url.includes("tasks/activity")) result = { activity: [{ seq: 3, task_id: "t-1", kind: "phase", summary: "Running", created_at: "2026-12-01T00:01:00Z" }], has_more: false };
    else if (url.includes("tasks/mark_seen")) result = {};
    else if (url.includes("tasks/changes")) result = { task_id: "t-1", kind: "ok", scope: "task_branch", files: [], truncated: false, reason: null };
    else if (url.includes("operator_chat/targets")) result = { targets: [{ kind: "planner", id: "planner-t-1", task_id: "t-1", name: "t-1", can_send: true, status: "running" }, { kind: "manager", id: "manager", name: "Manager", can_send: true }] };
    else if (url.includes("operator_chat/messages")) result = { messages: MESSAGES };
    else if (url.includes("operator_chat/sessions")) result = { sessions: [{ session_id: "web-1", channel: "web", last_message: "Hi", last_at: "2026-12-01T00:00:00Z" }] };
    else if (url.includes("chat/turn")) result = { turn: null };
    else if (url.includes("chat/settings")) result = { stop_enabled: false };
    else if (url.includes("gates/thread")) result = { messages: [] };
    return new Response(JSON.stringify({ status: "ok", result }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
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
    projects: [{ project_id: "p-1", name: "Shop", work_dir: "", task_count: 1, active_count: 1 } as never],
    projectsRoot: "", error: "", reload: vi.fn(),
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  delete (HTMLElement.prototype as { requestFullscreen?: unknown }).requestFullscreen;
});

describe("Work conversation full screen", () => {
  it("enters and exits full screen for a task conversation via API, hides global sidebar/task list/right column, restores column widths, and keeps new questions visible", async () => {
    vi.useFakeTimers();
    const api = installFullscreenApi("grants");
    window.localStorage.setItem("looper.work.col-left", "24");
    window.localStorage.setItem("looper.work.col-right", "22");
    window.localStorage.setItem("looper.work.right-collapsed", "false");
    try {
      await render(<App />);
      const sidebar = host.querySelector<HTMLElement>('aside[aria-label="Navigation"]')!;
      const taskListPane = host.querySelector<HTMLElement>('aside[aria-label="任务列表"]')!;
      const rightAside = host.querySelector<HTMLElement>('aside[aria-label="任务详情"]')!;
      const listClassBefore = taskListPane.className;
      const rightClassBefore = rightAside.className;
      expect(taskListPane.style.width).toBe("24rem");
      expect(rightAside.style.width).toBe("22rem");
      // 1 sidebar resize handle + 2 Work column handles = 3 separators
      expect(host.querySelectorAll('[role="separator"]').length).toBe(3);

      const enterBtn = host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!;
      expect(enterBtn).not.toBeNull();
      await act(async () => { enterBtn.click(); });
      await settle();

      expect(api.requestFullscreen).toHaveBeenCalledOnce();
      const fullCol = host.querySelector<HTMLElement>('[data-work-fullscreen="api"]')!;
      expect(fullCol).not.toBeNull();
      expect(document.fullscreenElement).toBe(fullCol);

      // Global sidebar, task list, drag handles and right column are hidden; header, "现在", stream and input stay visible inside fullCol.
      expect(sidebar.hidden).toBe(true);
      expect(taskListPane.className).toContain("hidden");
      expect(rightAside.className).toContain("hidden");
      expect(host.querySelectorAll('[role="separator"]').length).toBe(0);
      expect(fullCol.querySelector('header[aria-label="当前任务"]')).not.toBeNull();
      expect(fullCol.querySelector("[data-now]")).not.toBeNull();
      expect(fullCol.querySelector('[aria-label="对话历史"]')).not.toBeNull();
      expect(fullCol.querySelector('textarea[aria-label="消息"]')).not.toBeNull();

      // A new question (user gate) arriving while full screen still shows inside the stream ("现在" block).
      currentTask = makeTask({
        status: "waiting_user",
        group: "needs_you",
        gates: [{
          step: "confirm-schema",
          step_id: "g-1",
          state: "open",
          topic: "Confirm DB migration",
          agenda: [{ id: "q1", question: "Should we keep the legacy column?", options: [], status: "open", answer: "" }],
          findings: "",
          summary: null,
          resolution: "",
          ended_by_user: false,
          plan_change: null,
          depends_on: [],
          waiting_on: "user",
          not_delivered: 0,
          retry_at: null,
          turns: 0,
          reminders: 0,
          opened_at: "2026-12-01T00:02:00Z",
          first_reply_at: null,
          closed_at: null,
          channel_posts: null,
        }],
      });
      await act(async () => { await vi.advanceTimersByTimeAsync(2_100); });
      await settle();
      expect(fullCol.querySelector("[data-now]")?.textContent).toContain("Should we keep the legacy column?");

      // Exit via the icon-only exit button restores sidebar, task list, drag handles and right column widths/classes.
      const exitBtn = fullCol.querySelector<HTMLButtonElement>('button[aria-label="退出全屏"]')!;
      expect(exitBtn).not.toBeNull();
      expect(exitBtn.getAttribute("aria-pressed")).toBe("true");
      await act(async () => { exitBtn.click(); });
      await settle();

      expect(api.exitFullscreen).toHaveBeenCalledOnce();
      expect(host.querySelector("[data-work-fullscreen]")).toBeNull();
      expect(sidebar.hidden).toBe(false);
      expect(taskListPane.className).toBe(listClassBefore);
      expect(rightAside.className).toBe(rightClassBefore);
      expect(taskListPane.style.width).toBe("24rem");
      expect(rightAside.style.width).toBe("22rem");
      expect(host.querySelectorAll('[role="separator"]').length).toBe(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not open the task finder outside a native fullscreen element", async () => {
    installFullscreenApi("grants");
    await render(<WorkPage sub="task/t-1" onNavigate={vi.fn()} />);
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!.click(); });
    await settle();
    const fullCol = host.querySelector<HTMLElement>('[data-work-fullscreen="api"]')!;
    expect(document.fullscreenElement).toBe(fullCol);

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true, cancelable: true }));
    });
    await settle();
    expect(host.querySelector('[aria-labelledby="work-find-title"]')).toBeNull();
    expect(document.fullscreenElement).toBe(fullCol);
  });

  it("still opens the task finder from the overlay fallback", async () => {
    installFullscreenApi("refuses");
    await render(<WorkPage sub="task/t-1" onNavigate={vi.fn()} />);
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!.click(); });
    await settle();
    expect(host.querySelector('[data-work-fullscreen="overlay"]')).not.toBeNull();

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true, cancelable: true }));
    });
    await settle();
    const finder = host.querySelector<HTMLElement>('[aria-labelledby="work-find-title"]');
    expect(finder).not.toBeNull();
    expect(host.querySelector('[data-work-fullscreen="overlay"]')!.contains(finder)).toBe(false);
  });

  it("works for the Digital Employee conversation and hides the right attention column when open", async () => {
    installFullscreenApi("grants");
    window.localStorage.setItem("looper.work.attention-collapsed", "false");
    await render(<WorkPage sub="manager" onNavigate={vi.fn()} />);

    const attention = host.querySelector<HTMLElement>('aside[aria-label="需要你处理"]')!;
    expect(attention).not.toBeNull();
    const enterBtn = host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!;
    expect(enterBtn).not.toBeNull();

    await act(async () => { enterBtn.click(); });
    await settle();

    const fullCol = host.querySelector<HTMLElement>('[data-work-fullscreen="api"]')!;
    expect(fullCol).not.toBeNull();
    expect(fullCol.querySelector("h1")?.textContent).toBe("前台秘书");
    expect(fullCol.querySelector('[aria-label="对话历史"]')).not.toBeNull();
    expect(fullCol.querySelector('textarea[aria-label="消息"]')).not.toBeNull();
    expect(attention.closest("[hidden]")).not.toBeNull();

    await act(async () => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    await settle();
    expect(host.querySelector("[data-work-fullscreen]")).toBeNull();
    expect(attention.closest("[hidden]")).toBeNull();
  });

  it("falls back to fixed overlay when the Fullscreen API is refused and exits on Esc", async () => {
    const api = installFullscreenApi("refuses");
    await render(<App />);

    const sidebar = host.querySelector<HTMLElement>('aside[aria-label="Navigation"]')!;
    const enterBtn = host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!;
    await act(async () => { enterBtn.click(); });
    await settle();

    expect(api.requestFullscreen).toHaveBeenCalledOnce();
    const overlay = host.querySelector<HTMLElement>('[data-work-fullscreen="overlay"]')!;
    expect(overlay).not.toBeNull();
    expect(overlay.className).toContain("fixed");
    expect(overlay.className).toContain("inset-0");
    expect(overlay.className).toContain("z-50");
    expect(sidebar.hidden).toBe(true);

    // Esc exits overlay without calling exitFullscreen.
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    await settle();
    expect(api.exitFullscreen).not.toHaveBeenCalled();
    expect(host.querySelector("[data-work-fullscreen]")).toBeNull();
    expect(sidebar.hidden).toBe(false);
  });

  it.each(["grants", "refuses"] as const)("keeps draft text and IME composition intact across enter and exit (%s)", async (mode) => {
    installFullscreenApi(mode);
    await render(<WorkPage sub="task/t-1" onNavigate={vi.fn()} />);

    const textareaBefore = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"]')!;
    await act(async () => { setTextareaValue(textareaBefore, "正在输入"); });
    expect(textareaBefore.value).toBe("正在输入");

    // Start an IME composition before entering full screen.
    await act(async () => {
      textareaBefore.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true, data: "" }));
      textareaBefore.dispatchEvent(new CompositionEvent("compositionupdate", { bubbles: true, data: "zhongwen" }));
    });

    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!.click(); });
    await settle();

    const textareaFull = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"]')!;
    // Same DOM node is preserved (not unmounted/reparented), so live IME composition survives.
    expect(textareaFull).toBe(textareaBefore);
    expect(textareaFull.value).toBe("正在输入");

    // Pressing Esc while composing does not exit full screen.
    await act(async () => {
      const composingEsc = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
      Object.defineProperty(composingEsc, "isComposing", { value: true });
      textareaFull.dispatchEvent(composingEsc);
    });
    await settle();
    expect(host.querySelector("[data-work-fullscreen]")).not.toBeNull();

    // Commit composition while in full screen, then exit and verify draft & DOM identity still hold.
    await act(async () => {
      setTextareaValue(textareaFull, "正在输入中文");
      textareaFull.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true, data: "中文" }));
    });
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="退出全屏"]')!.click(); });
    await settle();

    const textareaAfter = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"]')!;
    expect(textareaAfter).toBe(textareaBefore);
    expect(textareaAfter.value).toBe("正在输入中文");
  });

  it.each(["grants", "refuses"] as const)("restores scroll position after exiting full screen (%s)", async (mode) => {
    installFullscreenApi(mode);
    await render(<WorkPage sub="task/t-1" onNavigate={vi.fn()} />);

    const scroller = host.querySelector<HTMLElement>('[aria-label="对话历史"]')!;
    scroller.scrollTop = 240;
    await act(async () => { scroller.dispatchEvent(new Event("scroll")); });
    expect(scroller.scrollTop).toBe(240);

    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!.click(); });
    await settle();

    // Simulate viewport clamping scrollTop to 0 during full screen (e.g. taller/wider screen).
    scroller.scrollTop = 0;

    await act(async () => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    await settle();

    expect(host.querySelector("[data-work-fullscreen]")).toBeNull();
    expect(scroller.scrollTop).toBe(240);
  });

  it("preserves collapsed 48px global sidebar state across full screen enter and exit", async () => {
    installFullscreenApi("refuses");
    window.localStorage.setItem("looper.sidebar.collapsed", "true");
    await render(<App />);

    const sidebar = host.querySelector<HTMLElement>('aside[aria-label="Navigation"]')!;
    expect(sidebar.getAttribute("data-collapsed")).toBe("true");
    expect(sidebar.className).toContain("lg:w-12");

    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="全屏显示对话"]')!.click(); });
    await settle();
    expect(sidebar.hidden).toBe(true);

    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="退出全屏"]')!.click(); });
    await settle();
    expect(sidebar.hidden).toBe(false);
    expect(sidebar.getAttribute("data-collapsed")).toBe("true");
    expect(sidebar.className).toContain("lg:w-12");
  });
});
