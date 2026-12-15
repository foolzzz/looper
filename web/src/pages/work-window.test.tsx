// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkConversation, type WorkConversationProps } from "@/components/work-conversation";
import type { TaskDetail } from "@/lib/api";
import { clearWorkConversationMemory } from "@/lib/use-work-conversation-state";
import { fitWorkColumns, workColumnDragMax, WORK_CONVERSATION_MIN_PX } from "@/lib/work";
import { WorkPage } from "@/pages/work";

const api = vi.hoisted(() => ({
  fetchTaskDetail: vi.fn(),
  fetchChatMessages: vi.fn(),
  fetchChatTargets: vi.fn(),
  fetchTaskActivityWindow: vi.fn(),
  streamTaskActivity: vi.fn(),
  fetchGateThread: vi.fn(),
}));
vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), ...api }));
vi.mock("@/components/work-list", () => ({
  WorkList: ({ onCollapseLeft }: { onCollapseLeft?: () => void }) => (
    <aside>
      Tasks
      {onCollapseLeft && (
        <button type="button" aria-label="收起左栏" onClick={onCollapseLeft}>
          收起左栏
        </button>
      )}
    </aside>
  ),
}));
vi.mock("@/components/work-switcher", () => ({ WorkSwitcher: () => null }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const LONG_TITLE = "Refund a payment that already settled across two ledgers and a very long review title";
const LONG_PATH = "https://example.test/reviews/1234567890/files/src/payments/reconcile-settled-ledger.ts";

function detail(partial: Partial<TaskDetail> = {}): TaskDetail {
  return {
    task_id: "task 1", title: LONG_TITLE, group: "in_progress", status: "running",
    project_name: "Payments / North America / Production", created_at: "2026-01-01T00:00:00Z",
    steps: [], gates: [],
    ...partial,
  } as TaskDetail;
}

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 8; i += 1) await act(async () => { await Promise.resolve(); });
}

async function show(node: ReactNode) {
  await act(async () => { root.render(node); });
  await settle();
}

/** Storage and matchMedia are read on mount, so a second case needs a new tree. */
async function reopen(width = window.innerWidth) {
  window.innerWidth = width;
  act(() => root.unmount());
  root = createRoot(host);
  await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
}

function button(label: string): HTMLButtonElement | undefined {
  return [...host.querySelectorAll("button")].find((item) => item.textContent === label || item.getAttribute("aria-label") === label);
}

function page(): HTMLElement {
  return host.firstElementChild as HTMLElement;
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  clearWorkConversationMemory();
  api.fetchTaskDetail.mockReset();
  api.fetchChatMessages.mockReset();
  api.fetchChatTargets.mockReset();
  api.fetchTaskActivityWindow.mockReset();
  api.streamTaskActivity.mockReset();
  api.fetchGateThread.mockReset();
  api.fetchTaskDetail.mockResolvedValue(detail());
  api.fetchChatMessages.mockResolvedValue([]);
  api.fetchChatTargets.mockResolvedValue([]);
  api.fetchTaskActivityWindow.mockResolvedValue({ events: [], hasMore: false });
  api.streamTaskActivity.mockReturnValue(() => {});
  api.fetchGateThread.mockResolvedValue({ messages: [] });
  vi.stubGlobal("fetch", vi.fn(async (url: string) => Response.json({
    status: "ok",
    result: String(url).endsWith("/changes")
      ? { task_id: "task 1", kind: "ok", scope: "task_branch", truncated: false, reason: null, files: [
        { path: LONG_PATH, status: "modified", old_path: null },
      ] }
      : { activity: [{ seq: 1 }] },
  })));
  window.innerWidth = 1440;
  window.innerHeight = 900;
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

describe("work window columns", () => {
  it("hides right detail panel by default and toggles Work left pane via button and Cmd/Ctrl+\\", async () => {
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    expect(host.querySelector('aside[aria-label="任务详情"]')).toBeNull();
    expect(button("展开任务详情")).toBeTruthy();

    const leftPane = host.querySelector('aside[data-work-list-pane]') as HTMLElement;
    expect(leftPane.hidden).toBe(false);
    // Collapse button lives inside the left pane, not next to the center title.
    const centerHeader = host.querySelector('header[aria-label="当前任务"]')!;
    expect(centerHeader.querySelector('button[aria-label="收起左栏"]')).toBeNull();
    expect(leftPane.querySelector('button[aria-label="收起左栏"]')).not.toBeNull();

    // Collapse Work left pane via icon button inside WorkList.
    await act(async () => { button("收起左栏")?.click(); });
    expect(leftPane.hidden).toBe(true);
    expect(localStorage.getItem("looper.work.leftCollapsed")).toBe("true");
    expect(host.querySelector('[aria-label="调整左栏宽度"]')).toBeNull();
    // Center header now shows the expand button.
    expect(centerHeader.querySelector('button[aria-label="展开左栏"]')).not.toBeNull();

    // Expand again via Cmd+\ shortcut.
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "\\", metaKey: true, bubbles: true, cancelable: true }));
    });
    expect(leftPane.hidden).toBe(false);
    expect(localStorage.getItem("looper.work.leftCollapsed")).toBe("false");
    expect(centerHeader.querySelector('button[aria-label="展开左栏"]')).toBeNull();
  });

  it("restores clamped column widths and a separate collapsed state", async () => {
    localStorage.setItem("looper.work.col-left", "24");
    localStorage.setItem("looper.work.col-right", "30");
    localStorage.setItem("looper.work.right-collapsed", "false");
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    const list = host.querySelector('aside[aria-label="任务列表"]') as HTMLElement;
    const panel = host.querySelector('aside[aria-label="任务详情"]') as HTMLElement;
    expect(list.style.width).toBe("24rem");
    expect(panel.style.width).toBe("30rem");
    expect(panel.getAttribute("role")).toBeNull();
    expect(button("收起任务详情")).toBeTruthy();
    expect(button("展开任务详情")).toBeUndefined();

    localStorage.setItem("looper.work.col-left", "abc");
    localStorage.setItem("looper.work.col-right", "");
    localStorage.setItem("looper.work.right-collapsed", "true");
    await reopen();
    expect((host.querySelector('aside[aria-label="任务列表"]') as HTMLElement).style.width).toBe("20rem");
    expect(host.querySelector('aside[aria-label="任务详情"]')).toBeNull();
    expect(button("展开任务详情")?.getAttribute("aria-haspopup")).toBeNull();
    expect(button("收起任务详情")).toBeUndefined();

    localStorage.setItem("looper.work.col-left", "100");
    localStorage.setItem("looper.work.col-right", "1");
    localStorage.setItem("looper.work.right-collapsed", "false");
    await reopen();
    expect((host.querySelector('aside[aria-label="任务列表"]') as HTMLElement).style.width).toBe("28rem");
    expect((host.querySelector('aside[aria-label="任务详情"]') as HTMLElement).style.width).toBe("16rem");
  });

  it("keeps dragging when storage throws", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("denied"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("denied"); });
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    await act(async () => { button("展开任务详情")?.click(); });
    const list = host.querySelector('aside[aria-label="任务列表"]') as HTMLElement;
    const panel = host.querySelector('aside[aria-label="任务详情"]') as HTMLElement;
    expect(list.style.width).toBe("20rem");
    expect(panel.style.width).toBe("18rem");
    expect(host.textContent).toContain(LONG_TITLE);
    const handle = host.querySelector('[aria-label="调整左栏宽度"]') as HTMLElement;
    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 0, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 32, button: 0, pointerId: 1, bubbles: true }));
    });
    expect(list.style.width).toBe("22rem");
    expect(panel.style.width).toBe("18rem");
  });

  it("remembers a drag and arrow-key width for this browser", async () => {
    localStorage.setItem("looper.work.right-collapsed", "false");
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    const list = host.querySelector('aside[aria-label="任务列表"]') as HTMLElement;
    const handle = host.querySelector('[aria-label="调整左栏宽度"]') as HTMLElement;
    expect(host.querySelectorAll('[role="separator"]')).toHaveLength(2);
    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 0, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX: 16, button: 0, pointerId: 1, bubbles: true }));
    });
    await act(async () => {
      handle.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    });
    expect(list.style.width).toBe("22rem");
    expect(localStorage.getItem("looper.work.col-left")).toBe("22");
    await act(async () => { button("收起任务详情")?.click(); });
    expect(host.querySelector('aside[aria-label="任务详情"]')).toBeNull();
    expect(localStorage.getItem("looper.work.right-collapsed")).toBe("true");
    expect(localStorage.getItem("looper.work.col-right")).toBeNull();
    await act(async () => { button("展开任务详情")?.click(); });
    expect((host.querySelector('aside[aria-label="任务详情"]') as HTMLElement).style.width).toBe("18rem");
    expect(localStorage.getItem("looper.work.right-collapsed")).toBe("false");
  });
});

describe("work window breakpoints and drawers", () => {
  it("keeps three columns at 1440 when right panel is open and a fixed left column with a right drawer at 900", async () => {
    localStorage.setItem("looper.work.right-collapsed", "false");
    localStorage.setItem("looper.work.section.detail-changes", "true");
    window.innerWidth = 1440;
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    const panel = host.querySelector('aside[aria-label="任务详情"]') as HTMLElement;
    expect(page().className).toContain("overflow-x-hidden");
    expect(host.querySelectorAll('[role="separator"]')).toHaveLength(2);
    expect(panel.getAttribute("role")).toBeNull();
    expect(panel.className).not.toContain("fixed");

    await reopen(900);
    const list = host.querySelector('aside[aria-label="任务列表"]') as HTMLElement;
    expect(list.style.width).toBe("20rem");
    expect(list.className).not.toContain("fixed");
    expect(host.querySelectorAll('[role="separator"]')).toHaveLength(0);
    expect(host.querySelector('aside[aria-label="任务详情"]')).toBeNull();
    await act(async () => { button("展开任务详情")?.click(); });
    await settle();
    const drawer = host.querySelector('[role="dialog"]') as HTMLElement;
    expect(drawer.getAttribute("aria-modal")).toBe("true");
    expect(drawer.className).toContain("fixed");
    expect(drawer.className).not.toContain("inset-0");
    expect(drawer.className).toContain("w-[min(24rem,calc(100vw-3rem))]");
    expect(drawer.contains(host.querySelector('textarea[aria-label="消息"]'))).toBe(false);
    const path = drawer.querySelector("li span[title]") as HTMLElement;
    expect(path.title).toBe(LONG_PATH);
    expect(path.className).toContain("[overflow-wrap:anywhere]");
  });

  it("keeps the left list in flow at 700px and opens drawers below 640px, trapping focus and closing only the top layer", async () => {
    window.innerWidth = 700;
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    const inFlowList = host.querySelector('aside[aria-label="任务列表"]') as HTMLElement;
    expect(inFlowList.hidden).toBe(false);
    expect(inFlowList.className).not.toContain("fixed");

    await reopen(600);
    const heading = host.querySelector("h1") as HTMLElement;
    const project = heading.parentElement?.parentElement?.querySelector("p") as HTMLElement;
    const link = host.querySelector('a[href="#tasks/task%201"]') as HTMLAnchorElement;
    const status = heading.nextElementSibling as HTMLElement;
    expect(page().className).toContain("overflow-x-hidden");
    expect(heading.className).toContain("truncate");
    expect(heading.title).toBe(LONG_TITLE);
    expect(heading.textContent).toBe(LONG_TITLE);
    expect(status.textContent).toContain("运行中");
    expect(status.compareDocumentPosition(project) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(project.className).toContain("truncate");
    expect(project.title).toContain("Payments");
    expect(project.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(link.className).toContain("truncate");
    expect(link.title).toBe("#tasks/task 1");
    expect(link.textContent).toBe("打开任务页面");
    const slot = host.querySelector("[data-work-now]") as HTMLElement;
    const history = host.querySelector('[aria-label="对话历史"]') as HTMLElement;
    const composer = host.querySelector('textarea[aria-label="消息"]') as HTMLElement;
    expect(history.contains(slot)).toBe(false);
    expect(history.contains(composer)).toBe(false);
    expect(slot.compareDocumentPosition(history) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(history.compareDocumentPosition(composer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(history.className).toContain("overflow-y-auto");
    const list = host.querySelector('aside[aria-label="任务列表"]') as HTMLElement;
    expect(list.hidden).toBe(true);
    expect(list.getAttribute("role")).toBeNull();
    expect(list.textContent).toContain("Tasks");

    const listOpener = button("打开任务列表") as HTMLButtonElement;
    const detailOpener = button("展开任务详情") as HTMLButtonElement;
    await act(async () => { listOpener.click(); });
    expect(list.getAttribute("role")).toBe("dialog");
    expect(list.getAttribute("aria-modal")).toBe("true");
    expect(document.activeElement).toBe(button("关闭"));
    expect(host.querySelector('textarea[aria-label="消息"]')?.closest("[inert]")).not.toBeNull();
    expect(list.className).toContain("w-[min(20rem,calc(100vw-3rem))]");

    await act(async () => { detailOpener.click(); });
    const detail = host.querySelector('aside[aria-label="任务详情"]') as HTMLElement;
    expect(detail.getAttribute("role")).toBe("dialog");
    expect(detail.className).toContain("w-[min(20rem,calc(100vw-3rem))]");
    expect(Number(detail.style.zIndex)).toBeGreaterThan(Number(list.style.zIndex));
    expect(document.activeElement?.textContent).toBe("关闭任务详情");
    const focusable = [...detail.querySelectorAll<HTMLElement>("button:not(:disabled), a[href], summary")];
    focusable.at(-1)?.focus();
    await act(async () => { detail.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true })); });
    expect(document.activeElement).toBe(focusable[0]);

    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(host.querySelector('aside[aria-label="任务详情"]')).toBeNull();
    expect(list.getAttribute("role")).toBe("dialog");
    expect(document.activeElement).toBe(button("关闭"));
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(list.hidden).toBe(true);
    expect(list.getAttribute("role")).toBeNull();
    expect(document.activeElement).toBe(listOpener);
    expect(host.querySelector('textarea[aria-label="消息"]')?.closest("[inert]")).toBeNull();
  });
});

describe("work window message scroll", () => {
  function geometry() {
    let height = 120;
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) {
      return this.getAttribute("aria-label") === "对话历史" ? height : 0;
    });
    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
      if (this.getAttribute("aria-label") !== "对话历史") return 0;
      return [...this.querySelectorAll<HTMLElement>("[data-feed-key]")].length * 60;
    });
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  }

  const message = (id: string) => ({ id, role: "assistant", content: id, created_at: "2026-01-01T00:00:00Z" });
  function pane(ids: string[], extra: Partial<WorkConversationProps> = {}) {
    return <WorkConversation identity={{ kind: "planner", taskId: "jump" }} canSend messages={ids.map(message)}
      history="ready" draft="" onDraft={() => {}} staged={[]} onStaged={() => {}} onSend={() => {}} {...extra} />;
  }
  const history = () => host.querySelector('[aria-label="对话历史"]') as HTMLElement;
  const jump = () => button("跳到最新");
  const flush = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

  it("lands a fresh conversation on the newest row and offers a jump only after newer rows arrive", async () => {
    geometry();
    await act(async () => { root.render(pane(["1", "2", "3", "4", "5"])); });
    await flush();
    expect(history().scrollTop).toBe(history().scrollHeight);
    expect(jump()).toBeUndefined();
    history().scrollTop = 0;
    await act(async () => { history().dispatchEvent(new Event("scroll")); });
    expect(jump()).toBeUndefined();
    const stayed = history().scrollTop;
    await act(async () => { root.render(pane(["1", "2", "3", "4", "5", "6"])); });
    await flush();
    expect(history().scrollHeight - history().scrollTop - history().clientHeight).toBeGreaterThan(48);
    expect(history().scrollTop).toBe(stayed);
    expect(jump()).toBeTruthy();
    await act(async () => { jump()?.click(); });
    expect(history().scrollTop).toBe(history().scrollHeight);
    expect(jump()).toBeUndefined();
  });

  it("hides the jump control when the reader returns to the bottom", async () => {
    geometry();
    await act(async () => { root.render(pane(["1", "2", "3", "4", "5"])); });
    await flush();
    history().scrollTop = 0;
    await act(async () => { history().dispatchEvent(new Event("scroll")); });
    await act(async () => { root.render(pane(["1", "2", "3", "4", "5", "6"])); });
    await flush();
    expect(jump()).toBeTruthy();
    history().scrollTop = history().scrollHeight;
    await act(async () => { history().dispatchEvent(new Event("scroll")); });
    expect(jump()).toBeUndefined();
  });
});

describe("fitWorkColumns", () => {
  it("keeps the conversation at 480px by shrinking the right column first", () => {
    expect(WORK_CONVERSATION_MIN_PX).toBe(480);
    expect(fitWorkColumns({ viewportPx: 1100, rootPx: 16, leftRem: 28, rightRem: 32, rightOpen: true }))
      .toEqual({ leftRem: 21.7, rightRem: 16 });
    expect(fitWorkColumns({ viewportPx: 1280, rootPx: 16, leftRem: 28, rightRem: 32, rightOpen: true }))
      .toEqual({ leftRem: 28, rightRem: 21 });
    expect(fitWorkColumns({ viewportPx: 1440, rootPx: 16, leftRem: 24, rightRem: 30, rightOpen: true }))
      .toEqual({ leftRem: 24, rightRem: 30 });
    expect(fitWorkColumns({ viewportPx: 1100, rootPx: 16, leftRem: 20, rightRem: 18, rightOpen: true }))
      .toEqual({ leftRem: 20, rightRem: 17.7 });
    // A reserved panel (the manager attention column) comes out of the conversation budget.
    expect(fitWorkColumns({ viewportPx: 1200, rootPx: 16, leftRem: 28, rightRem: 18, rightOpen: false, reservedPx: 320 }))
      .toEqual({ leftRem: 24.5, rightRem: 0 });
    // Below the rem minima, the sides still give way so the conversation holds 480px.
    expect(fitWorkColumns({ viewportPx: 900, rootPx: 16, leftRem: 16, rightRem: 16, rightOpen: true }))
      .toEqual({ leftRem: 16, rightRem: 9.2 });
  });

  it("returns the stored widths again once the viewport can hold them", () => {
    const stored = { rootPx: 16, leftRem: 28, rightRem: 32, rightOpen: true };
    expect(fitWorkColumns({ ...stored, viewportPx: 1100 })).toEqual({ leftRem: 21.7, rightRem: 16 });
    expect(fitWorkColumns({ ...stored, viewportPx: 1920 })).toEqual({ leftRem: 28, rightRem: 32 });
  });

  it("stops a drag where the conversation would drop below 480px", () => {
    expect(workColumnDragMax({ side: "right", viewportPx: 1280, rootPx: 16, otherRem: 20, rightOpen: true })).toBe(29);
    expect(workColumnDragMax({ side: "left", viewportPx: 1280, rootPx: 16, otherRem: 32, rightOpen: true })).toBe(17);
    expect(workColumnDragMax({ side: "left", viewportPx: 1280, rootPx: 16, otherRem: 18, rightOpen: true })).toBe(28);
    expect(workColumnDragMax({ side: "right", viewportPx: 1100, rootPx: 16, otherRem: 16, rightOpen: true })).toBe(21.7);
    expect(workColumnDragMax({ side: "left", viewportPx: 1100, rootPx: 16, otherRem: 16, rightOpen: true })).toBe(21.7);
  });
});

describe("work window viewport clamp", () => {
  function aside(label: string): HTMLElement {
    return host.querySelector(`aside[aria-label="${label}"]`) as HTMLElement;
  }
  function paintedConversation(viewport: number): number {
    const left = Number.parseFloat(aside("任务列表").style.width);
    const detail = host.querySelector('aside[aria-label="任务详情"]') as HTMLElement | null;
    const right = detail && !detail.className.includes("fixed") ? Number.parseFloat(detail.style.width) : 0;
    return viewport - left * 16 - right * 16 - host.querySelectorAll('[role="separator"]').length * 8;
  }
  async function drag(label: string, clientX: number) {
    const handle = host.querySelector(`[aria-label="${label}"]`) as HTMLElement;
    await act(async () => {
      handle.dispatchEvent(new PointerEvent("pointerdown", { clientX: 0, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointermove", { clientX, button: 0, pointerId: 1, bubbles: true }));
      handle.dispatchEvent(new PointerEvent("pointerup", { clientX, button: 0, pointerId: 1, bubbles: true }));
    });
  }
  async function resizeTo(width: number) {
    window.innerWidth = width;
    await act(async () => { window.dispatchEvent(new Event("resize")); });
  }

  it("stops drags at 1280 and at 1100 before the conversation is under 480px", async () => {
    localStorage.setItem("looper.work.right-collapsed", "false");
    window.innerWidth = 1280;
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    await drag("调整右栏宽度", -4000);
    expect(aside("任务列表").style.width).toBe("20rem");
    expect(aside("任务详情").style.width).toBe("29rem");
    expect(host.querySelector('[aria-label="调整右栏宽度"]')?.getAttribute("aria-valuemax")).toBe("29");
    expect(paintedConversation(1280)).toBeGreaterThanOrEqual(480);

    localStorage.setItem("looper.work.col-left", "16");
    localStorage.setItem("looper.work.col-right", "32");
    await reopen(1280);
    await drag("调整左栏宽度", 4000);
    expect(aside("任务列表").style.width).toBe("17rem");
    expect(aside("任务详情").style.width).toBe("32rem");
    expect(paintedConversation(1280)).toBeGreaterThanOrEqual(480);

    localStorage.setItem("looper.work.col-left", "16");
    localStorage.setItem("looper.work.col-right", "16");
    await reopen(1100);
    expect(host.querySelectorAll('[role="separator"]')).toHaveLength(2);
    await drag("调整右栏宽度", -4000);
    expect(aside("任务详情").style.width).toBe("21.7rem");
    expect(aside("任务列表").style.width).toBe("16rem");
    expect(paintedConversation(1100)).toBeGreaterThanOrEqual(480);

    localStorage.setItem("looper.work.col-left", "16");
    localStorage.setItem("looper.work.col-right", "16");
    await reopen(1100);
    await drag("调整左栏宽度", 4000);
    expect(aside("任务列表").style.width).toBe("21.7rem");
    expect(aside("任务详情").style.width).toBe("16rem");
    expect(paintedConversation(1100)).toBeGreaterThanOrEqual(480);
    expect(host.querySelector('[aria-label="调整左栏宽度"]')?.getAttribute("aria-valuemax")).toBe("21.7");
  });

  it("re-clamps stored widths on load and on resize, and restores them when the viewport grows", async () => {
    localStorage.setItem("looper.work.right-collapsed", "false");
    localStorage.setItem("looper.work.col-left", "28");
    localStorage.setItem("looper.work.col-right", "32");
    window.innerWidth = 1100;
    await show(<WorkPage sub="task/task%201" onNavigate={vi.fn()} />);
    expect(aside("任务列表").style.width).toBe("21.7rem");
    expect(aside("任务详情").style.width).toBe("16rem");
    expect(paintedConversation(1100)).toBeGreaterThanOrEqual(480);
    expect(localStorage.getItem("looper.work.col-left")).toBe("28");
    expect(localStorage.getItem("looper.work.col-right")).toBe("32");
    // Dragging into the stop does not replace the wider stored preference.
    await drag("调整右栏宽度", -4000);
    expect(localStorage.getItem("looper.work.col-right")).toBe("32");
    expect(aside("任务详情").style.width).toBe("16rem");

    await resizeTo(1600);
    expect(aside("任务列表").style.width).toBe("28rem");
    expect(aside("任务详情").style.width).toBe("32rem");
    expect(paintedConversation(1600)).toBeGreaterThanOrEqual(480);
    expect(localStorage.getItem("looper.work.col-left")).toBe("28");
    expect(localStorage.getItem("looper.work.col-right")).toBe("32");

    await resizeTo(1100);
    expect(aside("任务列表").style.width).toBe("21.7rem");
    expect(aside("任务详情").style.width).toBe("16rem");
    expect(paintedConversation(1100)).toBeGreaterThanOrEqual(480);
    expect(localStorage.getItem("looper.work.col-left")).toBe("28");
  });
});
