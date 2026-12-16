// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { buildFileTree, FILE_PATH_DRAG_MIME, filterFileTree, WorkFileExplorer } from "@/components/work-file-explorer";
import {
  buildElementSelector,
  formatDesignElementContext,
  sanitizePreviewUrl,
  WorkLivePreview,
} from "@/components/work-live-preview";
import {
  listPersistedWorkSplitContexts,
  readWorkSplitContextState,
  readWorkSplitState,
  WORK_SPLIT_LRU_MAX,
  workSplitContextKey,
  WorkSplitPane,
  workSplitStorageKey,
  writeWorkSplitContextState,
  writeWorkSplitState,
  type WorkSplitInspectorTab,
} from "@/components/work-split-pane";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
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
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WorkSplitPane", () => {
  it("switches inspector tabs, adjusts ratio via keyboard, and closes", async () => {
    let tab: WorkSplitInspectorTab = "files";
    const onTabChange = vi.fn((next: WorkSplitInspectorTab) => { tab = next; });
    const onClose = vi.fn();

    const renderPane = () => (
      <WorkSplitPane
        left={<div>对话主视图</div>}
        activeTab={tab}
        onTabChange={onTabChange}
        onClose={onClose}
        renderRight={(active) => <div>检查器:{active}</div>}
      />
    );

    await act(async () => { root.render(renderPane()); });
    expect(host.textContent).toContain("对话主视图");
    expect(host.textContent).toContain("检查器:files");

    const previewTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((b) => b.textContent?.includes("实时预览"))!;
    await act(async () => { previewTab.click(); });
    expect(onTabChange).toHaveBeenCalledWith("preview");

    await act(async () => { root.render(renderPane()); });
    expect(host.textContent).toContain("检查器:preview");

    const sep = host.querySelector<HTMLElement>('[role="separator"]')!;
    expect(sep.getAttribute("aria-valuenow")).toBe("50");
    await act(async () => {
      sep.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    });
    expect(sep.getAttribute("aria-valuenow")).toBe("53");
    await act(async () => {
      sep.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true }));
    });
    expect(sep.getAttribute("aria-valuenow")).toBe("28");

    const closeBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭分屏"]')!;
    await act(async () => { closeBtn.click(); });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("persists open state, split ratio and inspector tab per task in localStorage and handles restricted storage safely", async () => {
    writeWorkSplitState("task-a", { open: true, ratio: 62, tab: "diff" });
    expect(readWorkSplitState("task-a")).toEqual({ open: true, ratio: 62, tab: "diff" });
    expect(readWorkSplitState("task-b")).toEqual({ open: false, ratio: 50, tab: "files" });

    let activeTab: WorkSplitInspectorTab = "diff";
    const onTabChange = vi.fn((next: WorkSplitInspectorTab) => { activeTab = next; });
    const onClose = vi.fn();

    await act(async () => {
      root.render(
        <WorkSplitPane
          taskId="task-a"
          left={<div>对话</div>}
          activeTab={activeTab}
          onTabChange={onTabChange}
          onClose={onClose}
          renderRight={(t) => <div>{t}</div>}
        />,
      );
    });

    const sep = host.querySelector<HTMLElement>('[role="separator"]')!;
    expect(sep.getAttribute("aria-valuenow")).toBe("62");

    // Keyboard resize persists updated ratio.
    await act(async () => {
      sep.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    });
    expect(readWorkSplitState("task-a").ratio).toBe(65);

    // Switching inspector tab persists tab.
    const gitTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((b) => b.textContent?.includes("Git & PR"))!;
    await act(async () => { gitTab.click(); });
    expect(readWorkSplitState("task-a").tab).toBe("git_pr");

    // Closing persists open: false.
    const closeBtn = host.querySelector<HTMLButtonElement>('button[aria-label="关闭分屏"]')!;
    await act(async () => { closeBtn.click(); });
    expect(readWorkSplitState("task-a").open).toBe(false);

    // Corrupted JSON falls back cleanly.
    window.localStorage.setItem(workSplitStorageKey("task-bad"), "{not-json");
    expect(readWorkSplitState("task-bad")).toEqual({ open: false, ratio: 50, tab: "files" });

    // Restricted localStorage throwing SecurityError does not crash.
    const getSpy = vi.spyOn(window.localStorage, "getItem").mockImplementation(() => { throw new Error("SecurityError"); });
    const setSpy = vi.spyOn(window.localStorage, "setItem").mockImplementation(() => { throw new Error("QuotaExceededError"); });
    try {
      expect(readWorkSplitState("task-a")).toEqual({ open: false, ratio: 50, tab: "files" });
      expect(() => writeWorkSplitState("task-a", { open: true, ratio: 40, tab: "preview" })).not.toThrow();
    } finally {
      getSpy.mockRestore();
      setSpy.mockRestore();
    }
  });

  it("pops out using looperDesktop.popOutWindow in Electron and falls back to window.open in browsers", async () => {
    window.location.hash = "#work/task-99";
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    await act(async () => {
      root.render(
        <WorkSplitPane
          taskId="task-99"
          left={<div>对话</div>}
          activeTab="files"
          onTabChange={vi.fn()}
          onClose={vi.fn()}
          renderRight={(t) => <div>{t}</div>}
        />,
      );
    });

    const popOutBtn = host.querySelector<HTMLButtonElement>('button[aria-label="独立窗口打开"]')!;
    expect(popOutBtn).toBeTruthy();

    // Browser fallback calls window.open(href, "_blank").
    await act(async () => { popOutBtn.click(); });
    expect(openSpy).toHaveBeenCalledWith(window.location.href, "_blank");

    // Electron desktop bridge calls looperDesktop.popOutWindow({ hash }).
    const popOutWindow = vi.fn();
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { popOutWindow };
    await act(async () => { popOutBtn.click(); });
    expect(popOutWindow).toHaveBeenCalledWith({ hash: "#work/task-99" });
    expect(openSpy).toHaveBeenCalledTimes(1);
  });

  it("persists per-context split state across task/project/manager keys with bounded 30-entry LRU and EN localization", async () => {
    expect(workSplitContextKey({ kind: "task", id: "t-1" })).toBe("task:t-1");
    expect(workSplitContextKey({ kind: "project", name: "alpha" })).toBe("project:alpha");
    expect(workSplitContextKey({ kind: "manager", id: "ops" })).toBe("manager:ops");

    writeWorkSplitContextState("project:alpha", { open: true, ratio: 42, tab: "preview" });
    writeWorkSplitContextState("manager:ops", { open: true, ratio: 64, tab: "room" });
    expect(readWorkSplitContextState("project:alpha")).toEqual({ open: true, ratio: 42, tab: "preview" });
    expect(readWorkSplitContextState("manager:ops")).toEqual({ open: true, ratio: 64, tab: "room" });

    // Mount with contextKey="project:alpha" and EN locale.
    act(() => { applyLocale("en"); });
    await act(async () => {
      root.render(
        <WorkSplitPane
          contextKey="project:alpha"
          left={<div>Chat</div>}
          activeTab="preview"
          onTabChange={vi.fn()}
          onClose={vi.fn()}
          renderRight={(t) => <div>{t}</div>}
        />,
      );
    });
    const sep = host.querySelector<HTMLElement>('[role="separator"]')!;
    expect(sep.getAttribute("aria-valuenow")).toBe("42");
    expect(host.textContent).toContain("Files");
    expect(host.textContent).toContain("Preview");

    // Write > 30 entries and verify bounded LRU eviction (max 30).
    window.localStorage.clear();
    for (let i = 1; i <= WORK_SPLIT_LRU_MAX + 5; i += 1) {
      writeWorkSplitContextState(`task:ctx-${i}`, { open: true, ratio: 50, tab: "files" });
    }
    const persisted = listPersistedWorkSplitContexts();
    expect(persisted).toHaveLength(WORK_SPLIT_LRU_MAX);
    expect(persisted[0]).toBe(`task:ctx-${WORK_SPLIT_LRU_MAX + 5}`);
    expect(persisted).not.toContain("task:ctx-1");
    expect(persisted).not.toContain("task:ctx-5");
    expect(persisted).toContain("task:ctx-6");
  });

  it("toggles wide-screen 3-column split preset, persists secondary inspector state, and locks viewport overflow", async () => {
    act(() => { applyLocale("zh"); });
    const onClose = vi.fn();
    await act(async () => {
      root.render(
        <WorkSplitPane
          taskId="task-wide"
          left={<div>对话栏</div>}
          activeTab="files"
          onTabChange={vi.fn()}
          onClose={onClose}
          renderRight={(t) => <div data-rendered-inspector={t}>检查器:{t}</div>}
        />,
      );
    });

    const pane = host.querySelector<HTMLElement>("[data-work-split-pane]")!;
    expect(pane.dataset.splitColumns).toBe("2");
    expect(pane.className).toContain("min-h-0");
    expect(pane.className).toContain("min-w-0");
    expect(pane.className).toContain("overflow-hidden");
    expect(host.querySelector("[data-work-split-third]")).toBeNull();

    // Toggle to 3-column wide-screen preset.
    const preset3 = host.querySelector<HTMLButtonElement>('[data-split-preset="3"]')!;
    expect(preset3.getAttribute("aria-pressed")).toBe("false");
    await act(async () => { preset3.click(); });

    expect(pane.dataset.splitColumns).toBe("3");
    expect(preset3.getAttribute("aria-pressed")).toBe("true");
    const third = host.querySelector<HTMLElement>("[data-work-split-third]")!;
    expect(third).toBeTruthy();
    expect(third.className).toContain("min-h-0");
    expect(third.className).toContain("min-w-0");
    expect(third.className).toContain("overflow-hidden");
    expect(third.className).toContain("xl:flex");
    expect(third.textContent).toContain("检查器:diff");

    // Switch secondary column tab to preview and resize secondary separator via keyboard.
    const secondaryPreview = third.querySelector<HTMLButtonElement>('[data-secondary-tab="preview"]')!;
    await act(async () => { secondaryPreview.click(); });
    expect(third.textContent).toContain("检查器:preview");

    const secondarySep = host.querySelector<HTMLElement>('[data-work-split-separator="secondary"]')!;
    expect(secondarySep.getAttribute("aria-valuenow")).toBe("30");
    await act(async () => {
      secondarySep.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
    });
    expect(secondarySep.getAttribute("aria-valuenow")).toBe("33");

    // Verify localStorage persistence & restore across remount.
    expect(readWorkSplitState("task-wide")).toEqual({
      open: true,
      ratio: 50,
      tab: "files",
      columns: 3,
      secondaryTab: "preview",
      secondaryRatio: 33,
    });

    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(
        <WorkSplitPane
          taskId="task-wide"
          left={<div>对话栏</div>}
          activeTab="files"
          onTabChange={vi.fn()}
          onClose={onClose}
          renderRight={(t) => <div data-rendered-inspector={t}>检查器:{t}</div>}
        />,
      );
    });
    expect(host.querySelector<HTMLElement>("[data-work-split-pane]")?.dataset.splitColumns).toBe("3");
    expect(host.querySelector<HTMLElement>("[data-work-split-third]")?.textContent).toContain("检查器:preview");
    expect(host.querySelector<HTMLElement>('[data-work-split-separator="secondary"]')?.getAttribute("aria-valuenow")).toBe("33");

    // Switch back to 2-column preset clears 3-column state cleanly.
    const preset2 = host.querySelector<HTMLButtonElement>('[data-split-preset="2"]')!;
    await act(async () => { preset2.click(); });
    expect(host.querySelector("[data-work-split-third]")).toBeNull();
    expect(readWorkSplitState("task-wide")).toEqual({ open: true, ratio: 50, tab: "files" });

    // Single-column preset calls onClose.
    const preset1 = host.querySelector<HTMLButtonElement>('[data-split-preset="1"]')!;
    await act(async () => { preset1.click(); });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("mounts Computer Use tab lazily without fetching /api/v1/browser/* on initial Work shell mount", async () => {
    act(() => { applyLocale("zh"); });
    const fetchMock = vi.fn(async () =>
      Response.json({ status: "error", error: { code: "not_found", message: "disabled" } }, { status: 404 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    let tab: WorkSplitInspectorTab = "files";
    const onTabChange = vi.fn((next: WorkSplitInspectorTab) => { tab = next; });
    const renderPane = () => (
      <WorkSplitPane
        taskId="task-cu"
        left={<div>对话主视图</div>}
        activeTab={tab}
        onTabChange={onTabChange}
        onClose={vi.fn()}
        renderRight={(active) => <div>检查器:{active}</div>}
      />
    );

    await act(async () => { root.render(renderPane()); });
    await settle();
    // Critical guard: zero /api/v1/browser/* calls before selecting Computer Use tab.
    expect(fetchMock).not.toHaveBeenCalled();

    const cuTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((b) => b.textContent?.includes("画面实况"))!;
    expect(cuTab).toBeTruthy();
    await act(async () => { cuTab.click(); });
    expect(onTabChange).toHaveBeenCalledWith("computer");
    expect(readWorkSplitState("task-cu").tab).toBe("computer");

    await act(async () => { root.render(renderPane()); });
    await settle();
    expect(fetchMock).toHaveBeenCalled();
    expect(host.querySelector("[data-work-computer-use-panel]")).toBeTruthy();
    expect(host.textContent).toContain("前往开启受控浏览器与桌面操控");

    act(() => { applyLocale("en"); });
    expect(host.textContent).toContain("Computer Use");
  });
});

describe("WorkFileExplorer", () => {
  it("builds and filters nested file trees", () => {
    const tree = buildFileTree([
      { path: "src", kind: "dir", size: 0 },
      { path: "src/app.tsx", kind: "file", size: 120 },
      { path: "README.md", kind: "file", size: 42 },
    ]);
    expect(tree.map((n) => n.name)).toEqual(["src", "README.md"]);
    expect(tree[0].children.map((n) => n.path)).toEqual(["src/app.tsx"]);

    const filtered = filterFileTree(tree, "app.tsx");
    expect(filtered).toHaveLength(1);
    expect(filtered[0].children.map((n) => n.path)).toEqual(["src/app.tsx"]);
  });

  it("loads tree, previews markdown/image/code, references @path and sets drag payload", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url).includes("/tasks/files_list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            truncated: false,
            reason: null,
            entries: [
              { path: "docs", kind: "dir", size: 0 },
              { path: "docs/guide.md", kind: "file", size: 28 },
              { path: "logo.png", kind: "file", size: 16 },
              { path: "index.ts", kind: "file", size: 32 },
            ],
          },
        });
      }
      if (String(url).includes("/tasks/file_read")) {
        if (body.path === "docs/guide.md") {
          return Response.json({
            status: "ok",
            result: {
              task_id: "t-1",
              kind: "ok",
              path: "docs/guide.md",
              encoding: "utf-8",
              mime_type: "text/markdown",
              content: "# 使用说明\n\n内容正文",
              size: 28,
              truncated: false,
              binary: false,
              reason: null,
            },
          });
        }
        if (body.path === "logo.png") {
          return Response.json({
            status: "ok",
            result: {
              task_id: "t-1",
              kind: "ok",
              path: "logo.png",
              encoding: "base64",
              mime_type: "image/png",
              content: "data:image/png;base64,iVBORw0KGgo=",
              size: 16,
              truncated: false,
              binary: false,
              reason: null,
            },
          });
        }
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            path: "index.ts",
            encoding: "utf-8",
            mime_type: "text/plain",
            content: "export const ok = true;\n",
            size: 32,
            truncated: false,
            binary: false,
            reason: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onRef = vi.fn();
    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-1" onReferencePath={onRef} />);
    });
    await settle();

    // Expand docs folder and preview Markdown.
    const docsBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "docs")!;
    await act(async () => { docsBtn.click(); });
    const mdBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "guide.md")!;
    await act(async () => { mdBtn.click(); });
    await settle();
    expect(host.querySelector("h1")?.textContent).toBe("使用说明");

    // Click "引用到对话 (@path)" button.
    const refBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("引用到对话 (@path)"))!;
    await act(async () => { refBtn.click(); });
    expect(onRef).toHaveBeenCalledWith("@docs/guide.md");

    // Dragging a file sets @path payload.
    const indexBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "index.ts")!;
    const setData = vi.fn();
    const dragEvent = new Event("dragstart", { bubbles: true }) as unknown as DragEvent;
    Object.defineProperty(dragEvent, "dataTransfer", { value: { setData, effectAllowed: "none" } });
    await act(async () => { indexBtn.dispatchEvent(dragEvent); });
    expect(setData).toHaveBeenCalledWith(FILE_PATH_DRAG_MIME, "@index.ts");
    expect(setData).toHaveBeenCalledWith("text/plain", "@index.ts");

    // Preview image renders <img>.
    const imgBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "logo.png")!;
    await act(async () => { imgBtn.click(); });
    await settle();
    const img = host.querySelector<HTMLImageElement>("img");
    expect(img?.getAttribute("src")).toBe("data:image/png;base64,iVBORw0KGgo=");
  });
});

describe("WorkLivePreview", () => {
  it("validates preview URLs and formats captured element context", () => {
    expect(sanitizePreviewUrl("localhost:5173")).toEqual({ ok: true, url: "http://localhost:5173/" });
    expect(sanitizePreviewUrl("javascript:alert(1)").ok).toBe(false);

    const div = document.createElement("div");
    div.id = "hero";
    expect(buildElementSelector(div)).toBe("#hero");

    const md = formatDesignElementContext({
      tagName: "button",
      selector: "#submit-btn",
      textSnippet: "立即提交",
      outerHTMLSnippet: '<button id="submit-btn">立即提交</button>',
      computedStyles: {
        display: "inline-flex",
        color: "rgb(255, 255, 255)",
        backgroundColor: "rgb(99, 102, 241)",
        fontSize: "14px",
        padding: "8px 16px",
        margin: "0px",
        width: "96px",
        height: "36px",
      },
      rect: { width: 96, height: 36, x: 12, y: 24 },
    }, "http://127.0.0.1:5173/");
    expect(md).toContain("`#submit-btn`");
    expect(md).toContain("立即提交");
    expect(md).toContain("96×36px");
  });

  it("discovers local ports, switches viewport, captures same-origin elements and falls back safely on cross-origin", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/tasks/ports_list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            ports: [
              { port: 5173, host: "127.0.0.1", process: "vite", pid: 4001, url: "http://127.0.0.1:5173" },
              { port: 3000, host: "[::1]", process: "next", pid: 4002, url: "http://localhost:3000" },
            ],
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onInsert = vi.fn();
    await act(async () => {
      root.render(<WorkLivePreview taskId="t-1" onInsertElementContext={onInsert} />);
    });
    await settle();

    // Displays local port pills and auto-selects first port.
    expect(host.textContent).toContain("127.0.0.1:5173");
    expect(host.textContent).toContain("localhost:3000");
    const iframe = host.querySelector<HTMLIFrameElement>("iframe")!;
    expect(iframe).toBeTruthy();

    // Switch viewport to mobile (390px).
    const mobileBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("手机"))!;
    await act(async () => { mobileBtn.click(); });
    const shell = host.querySelector<HTMLElement>("[data-preview-frame-shell]")!;
    expect(shell.style.width).toBe("390px");

    // Simulate same-origin iframe document and enable Design Mode.
    const fakeDoc = document.implementation.createHTMLDocument("preview");
    const targetBtn = fakeDoc.createElement("button");
    targetBtn.id = "cta-primary";
    targetBtn.textContent = "开始体验";
    fakeDoc.body.appendChild(targetBtn);
    Object.defineProperty(fakeDoc, "location", { value: { href: "http://127.0.0.1:5173/" }, configurable: true });
    Object.defineProperty(iframe, "contentDocument", { value: fakeDoc, configurable: true });
    Object.defineProperty(iframe, "contentWindow", { value: window, configurable: true });

    const designBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Design Mode"))!;
    await act(async () => { designBtn.click(); });
    await settle();

    await act(async () => {
      targetBtn.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    });
    expect(onInsert).toHaveBeenCalledTimes(1);
    expect(onInsert.mock.calls[0][0]).toContain("#cta-primary");
    expect(onInsert.mock.calls[0][0]).toContain("开始体验");

    // Simulate cross-origin SecurityError on iframe.contentDocument access: must not crash and must show fallback bar.
    Object.defineProperty(iframe, "contentDocument", {
      get() { throw new DOMException("Blocked a frame with origin", "SecurityError"); },
      configurable: true,
    });
    await act(async () => {
      iframe.dispatchEvent(new Event("load"));
    });
    await settle();
    expect(host.textContent).toContain("不同源");

    // Manual note fallback + URL quick-insert work cleanly.
    const noteInput = host.querySelector<HTMLInputElement>('input[aria-label="选中区域/选择器备注"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(noteInput, ".nav-bar 间距太大");
      noteInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const insertNoteBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("插入备注到对话"))!;
    await act(async () => { insertNoteBtn.click(); });
    expect(onInsert).toHaveBeenCalledTimes(2);
    expect(onInsert.mock.calls[1][0]).toContain(".nav-bar 间距太大");

    const urlBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("填入当前预览 URL 到对话"))!;
    await act(async () => { urlBtn.click(); });
    expect(onInsert).toHaveBeenCalledTimes(3);
    expect(onInsert.mock.calls[2][0]).toContain("http://127.0.0.1:5173");
  });
});
