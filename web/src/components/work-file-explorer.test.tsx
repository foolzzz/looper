// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkFileExplorer } from "@/components/work-file-explorer";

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
});
