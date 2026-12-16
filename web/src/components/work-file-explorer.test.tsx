// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  listPersistedFileTabContexts,
  readOpenFileTabsState,
  WORK_FILE_TABS_LRU_MAX,
  WorkFileExplorer,
  writeOpenFileTabsState,
} from "@/components/work-file-explorer";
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
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WorkFileExplorer quick-edit with optimistic lock", () => {
  it("toggles edit mode, shows dirty indicator, saves via Cmd+S and updates sha256", async () => {
    const writeBodies: Record<string, unknown>[] = [];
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
              { path: "src/app.ts", kind: "file", size: 22 },
              { path: "blob.bin", kind: "file", size: 12 },
            ],
          },
        });
      }
      if (String(url).includes("/tasks/file_read")) {
        if (body.path === "blob.bin") {
          return Response.json({
            status: "ok",
            result: {
              task_id: "t-1",
              kind: "ok",
              path: "blob.bin",
              encoding: null,
              mime_type: "application/octet-stream",
              content: "",
              size: 12,
              truncated: false,
              binary: true,
              sha256: "b".repeat(64),
              reason: null,
            },
          });
        }
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            path: "src/app.ts",
            encoding: "utf-8",
            mime_type: "text/plain",
            content: "export const v = 1;\n",
            size: 20,
            truncated: false,
            binary: false,
            sha256: "a".repeat(64),
            reason: null,
          },
        });
      }
      if (String(url).includes("/tasks/file_write")) {
        writeBodies.push(body);
        const content = String(body.content ?? "");
        return Response.json({
          status: "ok",
          result: {
            path: body.path,
            sha256: "c".repeat(64),
            bytes_written: new TextEncoder().encode(content).length,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-1" />);
    });
    await settle();

    // Binary file cannot be edited.
    const binBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "blob.bin")!;
    await act(async () => { binBtn.click(); });
    await settle();
    expect([...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "编辑")).toBeUndefined();

    // Expand src and open src/app.ts.
    const srcBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "src")!;
    await act(async () => { srcBtn.click(); });
    const appBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "app.ts")!;
    await act(async () => { appBtn.click(); });
    await settle();

    // Enter edit mode.
    const editBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "编辑")!;
    await act(async () => { editBtn.click(); });

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑文件内容"]')!;
    expect(textarea).toBeTruthy();
    expect(textarea.value).toBe("export const v = 1;\n");
    expect(host.querySelector("[data-dirty-indicator]")).toBeNull();

    // Modify content -> dirty indicator appears.
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(
        textarea,
        "export const v = 2;\n",
      );
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(host.querySelector("[data-dirty-indicator]")?.textContent).toContain("未保存");

    // Save via Cmd+S.
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "s", metaKey: true, bubbles: true, cancelable: true }));
    });
    await settle();

    expect(writeBodies).toHaveLength(1);
    expect(writeBodies[0]).toEqual({
      task_id: "t-1",
      path: "src/app.ts",
      content: "export const v = 2;\n",
      expected_sha256: "a".repeat(64),
    });
    expect(host.querySelector("[data-dirty-indicator]")).toBeNull();
    expect(host.textContent).toContain("已保存");

    // Second edit uses the updated sha256 ("c" * 64).
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(
        textarea,
        "export const v = 3;\n",
      );
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("保存 (⌘S)"))!;
    await act(async () => { saveBtn.click(); });
    await settle();

    expect(writeBodies).toHaveLength(2);
    expect(writeBodies[1].expected_sha256).toBe("c".repeat(64));
  });

  it("shows 409 conflict warning banner and reloads latest version on click", async () => {
    let readCount = 0;
    const writeBodies: Record<string, unknown>[] = [];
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
            entries: [{ path: "README.md", kind: "file", size: 12 }],
          },
        });
      }
      if (String(url).includes("/tasks/file_read")) {
        readCount += 1;
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            path: "README.md",
            encoding: "utf-8",
            mime_type: "text/markdown",
            content: readCount === 1 ? "# Old\n" : "# Agent Updated\n",
            size: readCount === 1 ? 6 : 16,
            truncated: false,
            binary: false,
            sha256: readCount === 1 ? "1".repeat(64) : "2".repeat(64),
            reason: null,
          },
        });
      }
      if (String(url).includes("/tasks/file_write")) {
        writeBodies.push(body);
        if (body.expected_sha256 === "1".repeat(64)) {
          return new Response(
            JSON.stringify({
              status: "error",
              error: {
                code: "conflict",
                message: "file changed on disk since last read",
                details: { reason: "sha256_mismatch", state: "2".repeat(64) },
              },
            }),
            { status: 409, headers: { "Content-Type": "application/json" } },
          );
        }
        return Response.json({
          status: "ok",
          result: {
            path: "README.md",
            sha256: "3".repeat(64),
            bytes_written: String(body.content).length,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-1" />);
    });
    await settle();

    const mdBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "README.md")!;
    await act(async () => { mdBtn.click(); });
    await settle();

    const editBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "编辑")!;
    await act(async () => { editBtn.click(); });

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑文件内容"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "# User Edit\n");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("保存 (⌘S)"))!;
    await act(async () => { saveBtn.click(); });
    await settle();

    // 409 conflict banner appears with Reload latest button.
    const banner = host.querySelector("[data-file-conflict-banner]");
    expect(banner).toBeTruthy();
    expect(banner?.textContent).toContain("409");

    const reloadBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("重新加载最新内容"))!;
    await act(async () => { reloadBtn.click(); });
    await settle();

    expect(host.querySelector("[data-file-conflict-banner]")).toBeNull();
    const reloadedTextarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑文件内容"]')!;
    expect(reloadedTextarea.value).toBe("# Agent Updated\n");

    // Save now succeeds with the refreshed sha256 ("2" * 64).
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(
        reloadedTextarea,
        "# Merged Edit\n",
      );
      reloadedTextarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveAfterReload = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("保存 (⌘S)"))!;
    await act(async () => { saveAfterReload.click(); });
    await settle();

    expect(writeBodies).toHaveLength(2);
    expect(writeBodies[1].expected_sha256).toBe("2".repeat(64));
    expect(host.textContent).toContain("已保存");
  });

  it("renders closeable open file tab strip, restores persisted tabs across remount/context switch, enforces 30-entry LRU, and localizes in EN", async () => {
    const readPaths: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url).includes("/tasks/files_list")) {
        const entries = body.task_id === "t-b"
          ? [{ path: "notes.md", kind: "file", size: 10 }]
          : [
              { path: "a.ts", kind: "file", size: 14 },
              { path: "b.ts", kind: "file", size: 14 },
            ];
        return Response.json({
          status: "ok",
          result: { task_id: body.task_id, kind: "ok", truncated: false, reason: null, entries },
        });
      }
      if (String(url).includes("/tasks/file_read")) {
        readPaths.push(`${body.task_id}:${body.path}`);
        return Response.json({
          status: "ok",
          result: {
            task_id: body.task_id,
            kind: "ok",
            path: body.path,
            encoding: "utf-8",
            mime_type: "text/plain",
            content: `content of ${body.path}\n`,
            size: 16,
            truncated: false,
            binary: false,
            sha256: "a".repeat(64),
            reason: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-a" />);
    });
    await settle();

    // Open a.ts and b.ts -> both appear in the tab strip, b.ts is active.
    const aBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "a.ts")!;
    await act(async () => { aBtn.click(); });
    await settle();
    const bBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "b.ts")!;
    await act(async () => { bBtn.click(); });
    await settle();

    expect(host.querySelectorAll("[data-file-tab]")).toHaveLength(2);
    expect(readOpenFileTabsState("task:t-a")).toEqual({
      openTabs: ["a.ts", "b.ts"],
      activePath: "b.ts",
    });

    // Switch to task t-b and open notes.md.
    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-b" />);
    });
    await settle();
    expect(host.querySelectorAll("[data-file-tab]")).toHaveLength(0);
    const notesBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "notes.md")!;
    await act(async () => { notesBtn.click(); });
    await settle();
    expect(readOpenFileTabsState("task:t-b")).toEqual({
      openTabs: ["notes.md"],
      activePath: "notes.md",
    });

    // Remount back to t-a -> restores exact openTabs & activePath ("b.ts").
    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-a" />);
    });
    await settle();
    expect([...host.querySelectorAll<HTMLElement>("[data-file-tab]")].map((el) => el.dataset.fileTab)).toEqual(["a.ts", "b.ts"]);
    expect(host.querySelector<HTMLElement>('[data-file-tab="b.ts"]')?.dataset.active).toBe("true");
    expect(host.textContent).toContain("content of b.ts");

    // Closing active tab b.ts activates a.ts and persists.
    const closeB = host.querySelector<HTMLButtonElement>('button[aria-label="关闭标签 b.ts"]')!;
    await act(async () => { closeB.click(); });
    await settle();
    expect(readOpenFileTabsState("task:t-a")).toEqual({
      openTabs: ["a.ts"],
      activePath: "a.ts",
    });
    expect(host.textContent).toContain("content of a.ts");

    // EN localization renders English tab labels & empty state after closing last tab.
    act(() => { applyLocale("en"); });
    await settle();
    const closeAEn = host.querySelector<HTMLButtonElement>('button[aria-label="Close tab a.ts"]')!;
    expect(closeAEn).toBeTruthy();
    await act(async () => { closeAEn.click(); });
    await settle();
    expect(host.textContent).toContain("Select a file from the left to preview");

    // Bounded LRU max 30 contexts.
    window.localStorage.clear();
    for (let i = 1; i <= WORK_FILE_TABS_LRU_MAX + 4; i += 1) {
      writeOpenFileTabsState(`task:lru-${i}`, { openTabs: [`f${i}.ts`], activePath: `f${i}.ts` });
    }
    const contexts = listPersistedFileTabContexts();
    expect(contexts).toHaveLength(WORK_FILE_TABS_LRU_MAX);
    expect(contexts[0]).toBe(`task:lru-${WORK_FILE_TABS_LRU_MAX + 4}`);
    expect(contexts).not.toContain("task:lru-1");
    expect(readPaths.length).toBeGreaterThan(0);
  });

  it("lists, uploads, previews, downloads, references, and deletes multimodal task attachments in zh/en", async () => {
    const uploadedPayloads: Record<string, unknown>[] = [];
    const deletedIds: string[] = [];
    let currentAttachments = [
      {
        attachment_id: "att_img001",
        filename: "mockup.png",
        stored_name: "att_img001-mockup.png",
        relative_path: ".looper-attachments/att_img001-mockup.png",
        mime_type: "image/png",
        size_bytes: 1536,
        sha256: "a".repeat(64),
        created_at: "2026-10-16T00:00:00Z",
      },
    ];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url).includes("/tasks/files_list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-att",
            kind: "ok",
            truncated: false,
            reason: null,
            entries: [
              { path: "README.md", kind: "file", size: 12 },
              ...currentAttachments.map((a) => ({ path: a.relative_path, kind: "file", size: a.size_bytes })),
            ],
          },
        });
      }
      if (String(url).includes("/tasks/attachments_list")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-att",
            kind: "ok",
            directory: ".looper-attachments",
            attachments: currentAttachments,
            reason: null,
          },
        });
      }
      if (String(url).includes("/tasks/attachment_upload")) {
        uploadedPayloads.push(body);
        const created = {
          attachment_id: "att_log002",
          filename: String(body.filename),
          stored_name: `att_log002-${String(body.filename)}`,
          relative_path: `.looper-attachments/att_log002-${String(body.filename)}`,
          mime_type: String(body.mime_type || "text/plain"),
          size_bytes: 11,
          sha256: "b".repeat(64),
          created_at: "2026-10-16T00:01:00Z",
        };
        currentAttachments = [...currentAttachments, created];
        return Response.json({
          status: "ok",
          result: { task_id: "t-att", attachment: created },
        });
      }
      if (String(url).includes("/tasks/attachment_delete")) {
        deletedIds.push(String(body.attachment_id));
        currentAttachments = currentAttachments.filter((a) => a.attachment_id !== body.attachment_id);
        return Response.json({
          status: "ok",
          result: { task_id: "t-att", attachment_id: String(body.attachment_id), deleted: true },
        });
      }
      if (String(url).includes("/tasks/file_read")) {
        if (String(body.path).endsWith(".png")) {
          return Response.json({
            status: "ok",
            result: {
              task_id: "t-att",
              kind: "ok",
              path: String(body.path),
              encoding: "base64",
              mime_type: "image/png",
              content: "data:image/png;base64,iVBORw0KGgo=",
              size: 1536,
              truncated: false,
              binary: false,
              sha256: "a".repeat(64),
              reason: null,
            },
          });
        }
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-att",
            kind: "ok",
            path: String(body.path),
            encoding: "utf-8",
            mime_type: "text/plain",
            content: "hello error",
            size: 11,
            truncated: false,
            binary: false,
            sha256: "b".repeat(64),
            reason: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onRef = vi.fn();
    act(() => { applyLocale("zh"); });
    await act(async () => {
      root.render(<WorkFileExplorer taskId="t-att" onReferencePath={onRef} />);
    });
    await settle();

    // Lists existing attachment with thumbnail, filename, type badge, and size.
    const section = host.querySelector("[data-task-attachments-section]")!;
    expect(section).toBeTruthy();
    expect(section.textContent).toContain("任务附件");
    expect(section.textContent).toContain("mockup.png");
    expect(section.textContent).toContain("PNG");
    expect(section.querySelector("img")?.getAttribute("src")).toBe("data:image/png;base64,iVBORw0KGgo=");

    // Reference attachment inserts @relative_path.
    const refBtn = host.querySelector<HTMLButtonElement>('button[aria-label="引用附件 @.looper-attachments/att_img001-mockup.png"]')!;
    await act(async () => { refBtn.click(); });
    expect(onRef).toHaveBeenCalledWith("@.looper-attachments/att_img001-mockup.png");

    // Upload a new file via drag-and-drop onto explorer.
    const explorer = host.querySelector("section")!;
    const logFile = new File(["hello error"], "trace.log", { type: "text/plain" });
    const dropEvent = new Event("drop", { bubbles: true, cancelable: true }) as unknown as DragEvent;
    Object.defineProperty(dropEvent, "dataTransfer", { value: { types: ["Files"], files: [logFile] } });
    await act(async () => { explorer.dispatchEvent(dropEvent); });
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    await settle();

    expect(uploadedPayloads).toHaveLength(1);
    expect(uploadedPayloads[0].filename).toBe("trace.log");
    expect(host.querySelector('[data-task-attachment="att_log002"]')).toBeTruthy();

    // Switch to English and delete attachment.
    act(() => { applyLocale("en"); });
    await settle();
    expect(host.querySelector("[data-task-attachments-section]")?.textContent).toContain("Task attachments");

    const delBtn = host.querySelector<HTMLButtonElement>('[data-delete-attachment="att_img001"]')!;
    expect(delBtn.getAttribute("aria-label")).toBe("Delete attachment mockup.png");
    await act(async () => { delBtn.click(); });
    await settle();

    expect(deletedIds).toEqual(["att_img001"]);
    expect(host.querySelector('[data-task-attachment="att_img001"]')).toBeNull();
  });

  it("supports projectId mode, synchronized line gutter, Tab/Shift+Tab indent, dirty tab confirmation, inline diff preview, and post-save reference", async () => {
    const projectWrites: Record<string, unknown>[] = [];
    const calledUrls: string[] = [];
    const confirmMock = vi.fn(() => false);
    vi.stubGlobal("confirm", confirmMock);

    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      calledUrls.push(String(url));
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url).includes("/projects/files_list")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "proj-1",
            kind: "ok",
            truncated: false,
            reason: null,
            entries: [
              { path: "main.ts", kind: "file", size: 28 },
              { path: "other.ts", kind: "file", size: 16 },
            ],
          },
        });
      }
      if (String(url).includes("/projects/file_read")) {
        return Response.json({
          status: "ok",
          result: {
            project_id: "proj-1",
            kind: "ok",
            path: String(body.path),
            encoding: "utf-8",
            mime_type: "text/plain",
            content: body.path === "main.ts" ? "line1\nline2\n" : "other\n",
            size: 12,
            truncated: false,
            binary: false,
            sha256: "d".repeat(64),
            reason: null,
          },
        });
      }
      if (String(url).includes("/projects/file_write")) {
        projectWrites.push(body);
        return Response.json({
          status: "ok",
          result: {
            path: body.path,
            sha256: "e".repeat(64),
            bytes_written: String(body.content ?? "").length,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onRef = vi.fn();
    act(() => { applyLocale("zh"); });
    await act(async () => {
      root.render(<WorkFileExplorer projectId="proj-1" onReferencePath={onRef} />);
    });
    await settle();

    // Project mode uses /projects/files_list and never touches task attachments.
    expect(calledUrls.some((u) => u.includes("/projects/files_list"))).toBe(true);
    expect(calledUrls.some((u) => u.includes("/tasks/attachments_list"))).toBe(false);

    // Open main.ts and enter edit mode.
    const mainBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "main.ts")!;
    await act(async () => { mainBtn.click(); });
    await settle();

    const editBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "编辑")!;
    await act(async () => { editBtn.click(); });

    // Gutter shows line numbers 1, 2, 3.
    const gutter = host.querySelector("[data-editor-gutter]")!;
    expect(gutter).toBeTruthy();
    expect(gutter.textContent).toContain("1");
    expect(gutter.textContent).toContain("2");

    // Tab inserts 2 spaces; Shift+Tab outdents 2 spaces.
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑文件内容"]')!;
    expect(textarea.getAttribute("wrap")).toBe("off");
    textarea.selectionStart = 0;
    textarea.selectionEnd = 0;
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true }));
    });
    expect(textarea.value).toBe("  line1\nline2\n");
    expect(host.querySelector("[data-tab-dirty-dot]")?.textContent).toContain("●");

    // Attempting to switch to other.ts, exit edit mode, or refresh while dirty prompts confirmation and cancels when declined.
    const otherBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "other.ts")!;
    await act(async () => { otherBtn.click(); });
    expect(confirmMock).toHaveBeenCalledTimes(1);
    expect(host.querySelector<HTMLElement>('[data-file-tab="main.ts"]')?.dataset.active).toBe("true");

    const exitEditBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "退出编辑")!;
    await act(async () => { exitEditBtn.click(); });
    expect(confirmMock).toHaveBeenCalledTimes(2);
    expect(host.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑文件内容"]')).not.toBeNull();

    const refreshBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "刷新")!;
    await act(async () => { refreshBtn.click(); });
    expect(confirmMock).toHaveBeenCalledTimes(3);

    // Toggle inline Preview Diff -> shows removed/added lines.
    const diffBtn = host.querySelector<HTMLButtonElement>("[data-preview-diff-toggle]")!;
    await act(async () => { diffBtn.click(); });
    const diffBox = host.querySelector("[data-editor-diff-preview]")!;
    expect(diffBox).toBeTruthy();
    expect(diffBox.querySelector('[data-diff-kind="remove"]')?.textContent).toContain("line1");
    expect(diffBox.querySelector('[data-diff-kind="add"]')?.textContent).toContain("  line1");

    // Switch back to editor and test Shift+Tab outdent, then modify and save.
    await act(async () => { diffBtn.click(); });
    const ta2 = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑文件内容"]')!;
    ta2.selectionStart = 2;
    ta2.selectionEnd = 2;
    await act(async () => {
      ta2.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", shiftKey: true, bubbles: true, cancelable: true }));
    });
    expect(ta2.value).toBe("line1\nline2\n");

    // Edit again and save -> posts to /projects/file_write and shows 1-click post-save reference button.
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(ta2, "line1 updated\nline2\n");
      ta2.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      ta2.dispatchEvent(new KeyboardEvent("keydown", { key: "s", metaKey: true, bubbles: true, cancelable: true }));
    });
    await settle();

    expect(projectWrites).toEqual([
      {
        project_id: "proj-1",
        path: "main.ts",
        content: "line1 updated\nline2\n",
        expected_sha256: "d".repeat(64),
      },
    ]);
    const savedRefBtn = host.querySelector<HTMLButtonElement>("[data-saved-reference-btn]")!;
    expect(savedRefBtn).toBeTruthy();
    await act(async () => { savedRefBtn.click(); });
    expect(onRef).toHaveBeenCalledWith("@main.ts");
  });
});
