// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkSplitPane } from "@/components/work-split-pane";
import { WorkNavigationHistory } from "@/lib/work-presence";
import { WorkPage } from "./work";

vi.mock("@/lib/use-projects", () => ({ useProjects: () => ({ projects: [{ project_id: "p1", name: "Alpha" }] }) }));
vi.mock("@/pages/project", () => ({ ProjectPage: () => <div data-mock-project="">Project View</div> }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 16; i += 1) await act(async () => { await Promise.resolve(); });
}

function stubWorkFetch() {
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url);
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
    let result: unknown = {};
    if (path.includes("work_list")) {
      const section = body.section;
      result = section === "open"
        ? {
            items: [
              { task_id: "t-1", title: "Task One", status: "running", group: "in_progress", project_id: "p1", project_name: "Alpha", waiting_gates: 0, needs_you: false, unseen: false, created_at: "2026-12-01T00:00:00Z" },
              { task_id: "t-2", title: "Task Two", status: "running", group: "in_progress", project_id: "p1", project_name: "Alpha", waiting_gates: 0, needs_you: false, unseen: false, created_at: "2026-12-02T00:00:00Z" },
              { task_id: "t-3", title: "Task Three", status: "running", group: "in_progress", project_id: "p1", project_name: "Alpha", waiting_gates: 0, needs_you: false, unseen: false, created_at: "2026-12-03T00:00:00Z" },
            ],
            schedules: [],
            next_cursor: null,
          }
        : { items: [], schedules: [], next_cursor: null };
    } else if (path.includes("tasks/detail")) {
      const tid = String(body.task_id ?? "t-1");
      result = {
        task_id: tid,
        title: `Title ${tid}`,
        project_id: "p1",
        project_name: "Alpha",
        status: "running",
        group: "in_progress",
      };
    } else if (path.includes("tasks/activity")) {
      result = { activity: [{ seq: 1, task_id: body.task_id, kind: "note", summary: "ok", created_at: "2026-12-02T00:00:00Z", worker: null }] };
    } else if (path.includes("task_conversations")) {
      result = { enabled: false };
    } else if (path.includes("operator_chat/messages")) {
      result = {
        messages: [
          { message_id: "m-1", role: "user", content: "Check alpha latency metrics", created_at: "2026-12-02T00:00:00Z" },
          { message_id: "m-2", role: "assistant", content: "Latency improved after caching alpha queries", created_at: "2026-12-02T00:00:05Z" },
        ],
      };
    } else if (path.includes("operator_chat/sessions")) {
      result = { sessions: [] };
    } else if (path.includes("manager_sessions/list")) {
      result = { sessions: [] };
    } else if (path.includes("operator_chat/targets")) {
      result = { targets: [] };
    } else if (path.includes("tasks/conversation")) {
      result = { rows: [], has_more: false };
    } else if (path.includes("tasks/list") || path.includes("tasks/page")) {
      result = { tasks: [], next_cursor: null };
    } else if (path.includes("knowledge")) {
      result = { documents: [], total_bytes: 0, limits: { max_docs: 100, max_bytes: 100000 } };
    } else if (path.includes("installs")) {
      result = { project: [], inherited: [] };
    } else if (path.includes("projects/")) {
      result = { project: { project_id: "p1", name: "Alpha", work_dir: "/tmp/alpha" }, documents: [], installs: [], skills: [] };
    } else if (path.includes("attention/summary")) {
      result = { enabled: false };
    }
    return new Response(JSON.stringify({ status: "ok", result }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }));
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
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

describe("WorkNavigationHistory", () => {
  it("tracks back/forward stacks, truncates forward branch on new push, and caps size", () => {
    const hist = new WorkNavigationHistory(3);
    hist.push("task/a");
    hist.push("task/b");
    hist.push("task/c");
    expect(hist.canBack()).toBe(true);
    expect(hist.canForward()).toBe(false);

    expect(hist.back()).toBe("task/b");
    expect(hist.canForward()).toBe(true);
    expect(hist.forward()).toBe("task/c");

    expect(hist.back()).toBe("task/b");
    hist.push("task/d");
    expect(hist.canForward()).toBe(false);
    expect(hist.back()).toBe("task/b");
    expect(hist.back()).toBe("task/a");
    expect(hist.back()).toBeNull();
  });
});

describe("WorkPage keyboard flow, Mod+F in-chat search & split-pane focus flash", () => {
  it("navigates prev/next via Mod+Shift+Arrow, jumps via Mod+1..9, and traverses history via Mod+[/] and mouse side buttons", async () => {
    stubWorkFetch();
    const navigated: string[] = [];
    let currentSub = "task/t-1";

    const renderPage = async (nextSub: string) => {
      currentSub = nextSub;
      await act(async () => {
        root.render(
          <WorkPage
            sub={currentSub}
            onNavigate={(s) => {
              navigated.push(s);
              currentSub = s;
            }}
          />,
        );
      });
      await settle();
    };

    await renderPage("task/t-1");

    // Mod+Shift+ArrowDown moves from task/t-1 -> task/t-2.
    await act(async () => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "ArrowDown",
          code: "ArrowDown",
          ctrlKey: true,
          shiftKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    expect(navigated.at(-1)).toBe("task/t-2");
    await renderPage("task/t-2");

    // Mod+Shift+ArrowUp moves back from task/t-2 -> task/t-1.
    await act(async () => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "ArrowUp",
          code: "ArrowUp",
          ctrlKey: true,
          shiftKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    expect(navigated.at(-1)).toBe("task/t-1");
    await renderPage("task/t-1");

    // Mod+3 is IGNORED in regular web browsers (no window.looperDesktop) to avoid hijacking browser tab switching.
    const visibleLinks = [...host.querySelectorAll<HTMLAnchorElement>('[data-work-list-pane] a[href^="#work/"]')];
    expect(visibleLinks.length).toBeGreaterThanOrEqual(3);
    const webDigitEvent = new KeyboardEvent("keydown", {
      key: "3",
      code: "Digit3",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    const navCountBeforeWebDigit = navigated.length;
    await act(async () => { window.dispatchEvent(webDigitEvent); });
    expect(webDigitEvent.defaultPrevented).toBe(false);
    expect(navigated.length).toBe(navCountBeforeWebDigit);

    // Inside Electron desktop (window.looperDesktop present), Mod+3 jumps to the 3rd visible item.
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { isDesktop: true };
    try {
      await act(async () => {
        window.dispatchEvent(
          new KeyboardEvent("keydown", {
            key: "3",
            code: "Digit3",
            ctrlKey: true,
            bubbles: true,
            cancelable: true,
          }),
        );
      });
    } finally {
      delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
    }
    const jumpedTarget = navigated.at(-1)!;
    expect(jumpedTarget).toBeTruthy();
    await renderPage(jumpedTarget);

    // Mod+[ navigates back in history to task/t-1.
    await act(async () => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "[",
          code: "BracketLeft",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    expect(navigated.at(-1)).toBe("task/t-1");
    await renderPage("task/t-1");

    // Mod+Shift+ArrowDown and Mod+[ / Mod+] are IGNORED inside editable inputs, .xterm terminals, and IME composition.
    const guardedCount = navigated.length;
    const composerTa = document.createElement("textarea");
    host.append(composerTa);
    composerTa.focus();
    const taArrow = new KeyboardEvent("keydown", {
      key: "ArrowDown",
      code: "ArrowDown",
      ctrlKey: true,
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    await act(async () => { composerTa.dispatchEvent(taArrow); });
    expect(taArrow.defaultPrevented).toBe(false);
    expect(navigated.length).toBe(guardedCount);
    composerTa.remove();

    const xtermHost = document.createElement("div");
    xtermHost.className = "xterm";
    const xtermInput = document.createElement("div");
    xtermInput.tabIndex = 0;
    xtermHost.append(xtermInput);
    host.append(xtermHost);
    xtermInput.focus();
    const xtermBracket = new KeyboardEvent("keydown", {
      key: "]",
      code: "BracketRight",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    await act(async () => { xtermInput.dispatchEvent(xtermBracket); });
    expect(xtermBracket.defaultPrevented).toBe(false);
    expect(navigated.length).toBe(guardedCount);
    xtermHost.remove();

    const imeArrow = new KeyboardEvent("keydown", {
      key: "ArrowDown",
      code: "ArrowDown",
      ctrlKey: true,
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    Object.defineProperty(imeArrow, "isComposing", { value: true });
    await act(async () => { window.dispatchEvent(imeArrow); });
    expect(imeArrow.defaultPrevented).toBe(false);
    expect(navigated.length).toBe(guardedCount);

    // Mouse side button 4 (forward) navigates forward to jumpedTarget.
    await act(async () => {
      window.dispatchEvent(new MouseEvent("mouseup", { button: 4, bubbles: true, cancelable: true }));
    });
    expect(navigated.at(-1)).toBe(jumpedTarget);
    await renderPage(jumpedTarget);

    // Mouse side button 3 (back) is ignored when originating inside a textarea.
    const countBefore = navigated.length;
    const ta = document.createElement("textarea");
    host.append(ta);
    await act(async () => {
      ta.dispatchEvent(new MouseEvent("mouseup", { button: 3, bubbles: true, cancelable: true }));
    });
    expect(navigated.length).toBe(countBefore);
    ta.remove();
  });

  it("opens Mod+F in-conversation find bar with match navigation and Esc cleanup, without hijacking non-conversation views", async () => {
    stubWorkFetch();
    await act(async () => {
      root.render(<WorkPage sub="manager" onNavigate={() => {}} />);
    });
    await settle();

    // Mod+F opens in-conversation find bar and prevents default browser find.
    const findEvent = new KeyboardEvent("keydown", {
      key: "f",
      code: "KeyF",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    await act(async () => {
      window.dispatchEvent(findEvent);
    });
    expect(findEvent.defaultPrevented).toBe(true);
    const input = host.querySelector<HTMLInputElement>('[data-work-chat-find-bar] input')!;
    expect(input).not.toBeNull();

    // Type "alpha" -> highlights both matches in the conversation messages.
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "alpha");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(host.querySelector("[data-chat-find-count]")?.textContent).toBe("1 / 2");
    expect(host.querySelectorAll("mark[data-chat-find-match]")).toHaveLength(2);
    expect(host.querySelectorAll('mark[data-chat-find-active="true"]')).toHaveLength(1);

    // Enter advances to match 2 / 2; Shift+Enter moves back to 1 / 2.
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector("[data-chat-find-count]")?.textContent).toBe("2 / 2");

    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", shiftKey: true, bubbles: true, cancelable: true }));
    });
    expect(host.querySelector("[data-chat-find-count]")?.textContent).toBe("1 / 2");

    // IME composing Enter/Escape inside find input are ignored.
    const imeEsc = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    Object.defineProperty(imeEsc, "isComposing", { value: true });
    await act(async () => { input.dispatchEvent(imeEsc); });
    expect(host.querySelector("[data-work-chat-find-bar]")).not.toBeNull();

    // Clicking elsewhere blurs find input; pressing Mod+F again re-focuses and selects it.
    input.blur();
    expect(document.activeElement).not.toBe(input);
    const selectSpy = vi.spyOn(input, "select");
    await act(async () => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key: "f", code: "KeyF", ctrlKey: true, bubbles: true, cancelable: true }),
      );
      await new Promise((r) => setTimeout(r, 10));
    });
    expect(document.activeElement).toBe(input);
    expect(selectSpy).toHaveBeenCalled();

    // Window Escape closes the find bar even when focus moved to transcript body.
    input.blur();
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector("[data-work-chat-find-bar]")).toBeNull();
    expect(host.querySelectorAll("mark[data-chat-find-match]")).toHaveLength(0);

    // Mod+F MUST NOT hijack when focus is inside .xterm or [data-diff-viewer].
    const diffHost = document.createElement("div");
    diffHost.setAttribute("data-diff-viewer", "");
    const diffBtn = document.createElement("button");
    diffHost.append(diffBtn);
    host.append(diffHost);
    diffBtn.focus();
    const diffFindEv = new KeyboardEvent("keydown", { key: "f", code: "KeyF", ctrlKey: true, bubbles: true, cancelable: true });
    await act(async () => { diffBtn.dispatchEvent(diffFindEv); });
    expect(diffFindEv.defaultPrevented).toBe(false);
    expect(host.querySelector("[data-work-chat-find-bar]")).toBeNull();
    diffHost.remove();

    // Mod+/ toggles keyboard shortcuts help overlay.
    await act(async () => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key: "/", code: "Slash", ctrlKey: true, bubbles: true, cancelable: true }),
      );
    });
    expect(host.querySelector("[data-work-shortcuts-help]")).not.toBeNull();
    expect(host.textContent).toContain("会话内查找");
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector("[data-work-shortcuts-help]")).toBeNull();

    // Non-conversation view (project page): Mod+F MUST NOT hijack browser find!
    await act(async () => {
      root.render(<WorkPage sub="project/p1" onNavigate={() => {}} />);
    });
    await settle();
    const projectFindEvent = new KeyboardEvent("keydown", {
      key: "f",
      code: "KeyF",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    await act(async () => {
      window.dispatchEvent(projectFindEvent);
    });
    expect(projectFindEvent.defaultPrevented).toBe(false);
    expect(host.querySelector("[data-work-chat-find-bar]")).toBeNull();
  });

  it("flashes split-pane border ring when switching focus between panes", async () => {
    vi.useFakeTimers();
    try {
      await act(async () => {
        root.render(
          <WorkSplitPane
            taskId="t-flash"
            left={<button type="button" data-left-btn="">Left</button>}
            activeTab="files"
            onTabChange={() => {}}
            onClose={() => {}}
            renderRight={() => <button type="button" data-right-btn="">Right</button>}
          />,
        );
      });

      const leftPane = host.querySelector<HTMLElement>("[data-work-split-left]")!;
      const rightPane = host.querySelector<HTMLElement>("[data-work-split-right]")!;
      const leftBtn = host.querySelector<HTMLButtonElement>("[data-left-btn]")!;
      const rightBtn = host.querySelector<HTMLButtonElement>("[data-right-btn]")!;

      // Initial focus on left pane does not flash yet.
      await act(async () => { leftBtn.focus(); });
      expect(leftPane.getAttribute("data-pane-focus-flash")).toBeNull();

      // Switching focus from left -> right triggers subtle border highlight flash on right pane.
      await act(async () => { rightBtn.focus(); });
      expect(rightPane.getAttribute("data-pane-focus-flash")).toBe("true");

      // Flash clears cleanly after timeout.
      await act(async () => { await vi.advanceTimersByTimeAsync(400); });
      expect(rightPane.getAttribute("data-pane-focus-flash")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});
