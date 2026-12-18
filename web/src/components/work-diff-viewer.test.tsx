// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  buildSplitRows,
  clearWorkDiffCache,
  diffCommentsStorageKey,
  diffDraftStorageKey,
  diffFileSignature,
  diffViewedStorageKey,
  formatReviewFeedback,
  parseUnifiedPatch,
  WorkDiffViewer,
  type TaskDiffFile,
} from "@/components/work-diff-viewer";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  clearWorkDiffCache();
  window.sessionStorage.clear();
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  clearWorkDiffCache();
  window.sessionStorage.clear();
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  vi.unstubAllGlobals();
});

const SAMPLE_PATCH = `diff --git a/src/app.ts b/src/app.ts
--- a/src/app.ts
+++ b/src/app.ts
@@ -1,3 +1,4 @@
 const a = 1;
-const b = 2;
+const b = 3;
+const c = 4;
 export { a, b };
`;

const SECOND_PATCH = `diff --git a/src/utils.ts b/src/utils.ts
--- a/src/utils.ts
+++ b/src/utils.ts
@@ -1,2 +1,3 @@
 export function ok() {
+  return true;
 }
`;

function makeFile(overrides: Partial<TaskDiffFile> = {}): TaskDiffFile {
  return {
    path: "src/app.ts",
    status: "modified",
    old_path: null,
    binary: false,
    truncated: false,
    additions: 2,
    deletions: 1,
    patch: SAMPLE_PATCH,
    ...overrides,
  };
}

describe("WorkDiffViewer", () => {
  it("parses unified patches into numbered lines and split rows", () => {
    const lines = parseUnifiedPatch(SAMPLE_PATCH);
    expect(lines.map((l) => [l.kind, l.oldLine, l.newLine])).toEqual([
      ["hunk", null, null],
      ["context", 1, 1],
      ["del", 2, null],
      ["add", null, 2],
      ["add", null, 3],
      ["context", 3, 4],
    ]);
    const split = buildSplitRows(lines);
    expect(split).toHaveLength(5);
    expect(split[2].left?.text).toBe("const b = 2;");
    expect(split[2].right?.text).toBe("const b = 3;");
    expect(split[3].left).toBeNull();
    expect(split[3].right?.text).toBe("const c = 4;");
  });

  it("formats line-level comments cleanly for agent rework in zh and en", () => {
    const sample = [
      { id: "1", path: "src/app.ts", line: 2, side: "new" as const, codeLine: "const b = 3;", body: "改为只读常量" },
      { id: "2", path: "src/app.ts", line: 2, side: "old" as const, codeLine: "const b = 2;", body: "Keep old value" },
    ];
    const zhText = formatReviewFeedback(sample, "zh");
    expect(zhText).toContain("`src/app.ts` (L2)");
    expect(zhText).toContain("旧行 L2");
    expect(zhText).toContain("改为只读常量");

    const enText = formatReviewFeedback(sample, "en");
    expect(enText).toContain("Please address the following line-level code review comments");
    expect(enText).toContain("`src/app.ts` (L2)");
    expect(enText).toContain("`src/app.ts` (old L2)");
    expect(enText).not.toContain("请根据以下");
  });

  it("loads tasks/diff, switches Unified/Split, adds a line review comment and sends it to the agent", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/tasks/diff")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            scope: "task_branch",
            truncated: false,
            reason: null,
            files: [makeFile()],
          },
        });
      }
      if (String(url).includes("/operator_chat/send")) {
        return Response.json({ status: "ok", result: { correlation_id: "c-1" } });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onSent = vi.fn();
    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-1" dispatchMode="planner" onSentToAgent={onSent} />);
    });
    await settle();

    expect(host.textContent).toContain("src/app.ts");
    expect(host.textContent).toContain("+2");
    expect(host.textContent).toContain("-1");

    // Add a review comment on line 2.
    const addBtn = host.querySelector<HTMLButtonElement>('button[aria-label="在 src/app.ts 第 2 行添加评审意见"]')!;
    await act(async () => { addBtn.click(); });
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入行级评审意见"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "请加上边界校验");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "保存意见")!;
    await act(async () => { saveBtn.click(); });
    expect(host.textContent).toContain("已暂存 1 条行级评审意见");

    // Switch to Split view and verify localized label + no crash.
    const splitBtn = host.querySelector<HTMLButtonElement>('button[data-diff-view-mode="split"]')!;
    expect(splitBtn.textContent).toContain("分栏");
    await act(async () => { splitBtn.click(); });
    expect(host.textContent).toContain("const c = 4;");

    // Send review comments to agent.
    const sendBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("发送给智能体修改"))!;
    await act(async () => { sendBtn.click(); });
    await settle();

    const sendCall = calls.find((c) => c.url.includes("/operator_chat/send"));
    expect(sendCall).toBeTruthy();
    expect(String(sendCall?.body.text)).toContain("src/app.ts");
    expect(String(sendCall?.body.text)).toContain("请加上边界校验");
    expect(onSent).toHaveBeenCalledOnce();
  });

  it("tracks per-file viewed progress in sessionStorage, auto-advances on check, and navigates to next unviewed", async () => {
    const fileA = makeFile({ path: "src/app.ts" });
    const fileB = makeFile({ path: "src/utils.ts", additions: 1, deletions: 0, patch: SECOND_PATCH });

    vi.stubGlobal("fetch", vi.fn(async () => Response.json({
      status: "ok",
      result: {
        task_id: "t-progress",
        kind: "ok",
        scope: "task_branch",
        truncated: false,
        reason: null,
        files: [fileA, fileB],
      },
    })));

    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-progress" />);
    });
    await settle();

    expect(host.querySelector('[data-testid="diff-viewed-progress"]')?.textContent).toContain("已审阅 0 / 2");

    // Click "下一未阅" to jump from src/app.ts to src/utils.ts while staying in combined "all" view.
    const nextBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("下一未阅"))!;
    await act(async () => { nextBtn.click(); });
    expect(host.querySelector("[data-diff-scope]")?.getAttribute("data-diff-scope")).toBe("all");
    expect(host.textContent).toContain("export function ok()");

    // Mark src/utils.ts as viewed -> persists signature.
    const utilsCheckbox = host.querySelector<HTMLInputElement>('input[data-diff-file-viewed="src/utils.ts"]')!;
    expect(utilsCheckbox.checked).toBe(false);
    await act(async () => { utilsCheckbox.click(); });

    expect(host.querySelector('[data-testid="diff-viewed-progress"]')?.textContent).toContain("已审阅 1 / 2");
    expect(host.textContent).toContain("const c = 4;");
    const persisted = JSON.parse(window.sessionStorage.getItem(diffViewedStorageKey("t-progress")) || "{}") as Record<string, string>;
    expect(persisted["src/utils.ts"]).toBe(diffFileSignature(fileB));

    // Mark src/app.ts as viewed -> progress becomes 2 / 2 and "下一未阅" disappears.
    const appCheckbox = host.querySelector<HTMLInputElement>('input[data-diff-file-viewed="src/app.ts"]')!;
    await act(async () => { appCheckbox.click(); });
    expect(host.querySelector('[data-testid="diff-viewed-progress"]')?.textContent).toContain("已审阅 2 / 2");
    expect([...host.querySelectorAll("button")].find((b) => b.textContent?.includes("下一未阅"))).toBeUndefined();
  });

  it("invalidates viewed state automatically when a file patch changes on refresh", async () => {
    let callCount = 0;
    const v1 = makeFile({ additions: 2, deletions: 1, patch: SAMPLE_PATCH });
    const v2 = makeFile({ additions: 3, deletions: 1, patch: `${SAMPLE_PATCH}+const d = 5;\n` });

    vi.stubGlobal("fetch", vi.fn(async () => {
      callCount += 1;
      return Response.json({
        status: "ok",
        result: {
          task_id: "t-sig",
          kind: "ok",
          scope: "task_branch",
          truncated: false,
          reason: null,
          files: [callCount === 1 ? v1 : v2],
        },
      });
    }));

    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-sig" />);
    });
    await settle();

    // Mark v1 viewed.
    const checkbox = host.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    await act(async () => { checkbox.click(); });
    expect(host.querySelector('[data-testid="diff-viewed-progress"]')?.textContent).toContain("已审阅 1 / 1");

    // Click refresh -> v2 arrives with a different signature, so viewed state resets to 0 / 1.
    const refreshBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("刷新"))!;
    await act(async () => { refreshBtn.click(); });
    await settle();

    expect(host.querySelector('[data-testid="diff-viewed-progress"]')?.textContent).toContain("已审阅 0 / 1");
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked).toBe(false);
  });

  it("sends review comments via mid-turn steer when available without falling back to sendChat", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/tasks/diff")) {
        return Response.json({
          status: "ok",
          result: { task_id: "t-steer", kind: "ok", scope: "task_branch", truncated: false, reason: null, files: [makeFile()] },
        });
      }
      if (String(url).includes("/operator_chat/send")) {
        return Response.json({ status: "ok", result: { correlation_id: "c-steer" } });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onSent = vi.fn();
    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-steer" onSentToAgent={onSent} />);
    });
    await settle();

    const addBtn = host.querySelector<HTMLButtonElement>('button[aria-label="在 src/app.ts 第 2 行添加评审意见"]')!;
    await act(async () => { addBtn.click(); });
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入行级评审意见"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "立即修复空指针");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "保存意见")!;
    await act(async () => { saveBtn.click(); });

    const steerBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("发送并纠偏"))!;
    await act(async () => { steerBtn.click(); });
    await settle();

    const sendCalls = calls.filter((c) => c.url.includes("/operator_chat/send"));
    expect(sendCalls).toHaveLength(1);
    expect(sendCalls[0].body.session_id).toBe("planner-t-steer");
    expect(sendCalls[0].body.delivery).toBe("steer");
    expect(String(sendCalls[0].body.text)).toContain("立即修复空指针");
    expect(onSent).toHaveBeenCalledOnce();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("中段纠偏");
  });

  it("gracefully falls back to sendChat when steer is unavailable and supports English locale", async () => {
    applyLocale("en");
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      if (String(url).includes("/tasks/diff")) {
        return Response.json({
          status: "ok",
          result: { task_id: "t-fb", kind: "ok", scope: "task_branch", truncated: false, reason: null, files: [makeFile()] },
        });
      }
      if (String(url).includes("/operator_chat/send") && body.delivery === "steer") {
        return new Response(
          JSON.stringify({ status: "error", error: { code: "not_running", message: "Task is idle" } }),
          { status: 409 },
        );
      }
      if (String(url).includes("/operator_chat/send")) {
        return Response.json({ status: "ok", result: { correlation_id: "c-fb" } });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const onSent = vi.fn();
    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-fb" dispatchMode="task" onSentToAgent={onSent} />);
    });
    await settle();

    expect(host.querySelector('[data-testid="diff-viewed-progress"]')?.textContent).toContain("Viewed 0 / 1");
    expect(host.textContent).toContain("Next unviewed");
    expect(host.querySelector('button[data-diff-view-mode="unified"]')?.textContent).toContain("Unified");
    expect(host.querySelector('button[data-diff-view-mode="split"]')?.textContent).toContain("Split");

    const addBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Add review comment on src/app.ts line 2"]')!;
    await act(async () => { addBtn.click(); });
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="Enter line review comment"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "Add null check");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Save comment")!;
    await act(async () => { saveBtn.click(); });

    const steerBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Send & Steer"))!;
    await act(async () => { steerBtn.click(); });
    await settle();

    const sendCalls = calls.filter((c) => c.url.includes("/operator_chat/send"));
    expect(sendCalls).toHaveLength(2);
    expect(sendCalls[0].body.delivery).toBe("steer");
    expect(sendCalls[1].body.delivery).toBeUndefined();
    expect(sendCalls[1].body.session_id).toBe("task-chat:t-fb");
    expect(String(sendCalls[1].body.text)).toContain("Add null check");
    expect(String(sendCalls[1].body.text)).toContain("Please address the following line-level code review comments");
    expect(onSent).toHaveBeenCalledOnce();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("regular chat");
  });

  it("preserves staged review comments and shows an error alert if both steer and fallback chat fail", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/tasks/diff")) {
        return Response.json({
          status: "ok",
          result: { task_id: "t-err", kind: "ok", scope: "task_branch", truncated: false, reason: null, files: [makeFile()] },
        });
      }
      return new Response(
        JSON.stringify({ status: "error", error: { code: "unavailable", message: "Service unavailable" } }),
        { status: 503 },
      );
    }));

    const onSent = vi.fn();
    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-err" onSentToAgent={onSent} />);
    });
    await settle();

    const addBtn = host.querySelector<HTMLButtonElement>('button[aria-label="在 src/app.ts 第 2 行添加评审意见"]')!;
    await act(async () => { addBtn.click(); });
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入行级评审意见"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "不要丢弃这条评论");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "保存意见")!;
    await act(async () => { saveBtn.click(); });

    const steerBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("发送并纠偏"))!;
    await act(async () => { steerBtn.click(); });
    await settle();

    expect(onSent).not.toHaveBeenCalled();
    expect(host.textContent).toContain("已暂存 1 条行级评审意见");
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Service unavailable");
  });

  it("defaults to Combined Continuous Multi-File view with sticky filter/jump bar and single-file filter click", async () => {
    const fileA = makeFile({ path: "src/app.ts" });
    const fileB = makeFile({ path: "src/utils.ts", additions: 1, deletions: 0, patch: SECOND_PATCH });

    vi.stubGlobal("fetch", vi.fn(async () => Response.json({
      status: "ok",
      result: {
        task_id: "t-combined",
        kind: "ok",
        scope: "task_branch",
        truncated: false,
        reason: null,
        files: [fileA, fileB],
      },
    })));

    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-combined" />);
    });
    await settle();

    // Combined multi-file view renders both changed files simultaneously.
    expect(host.querySelector('[data-diff-scope]')?.getAttribute("data-diff-scope")).toBe("all");
    expect(host.querySelectorAll("[data-diff-file-section]")).toHaveLength(2);
    expect(host.textContent).toContain("const c = 4;");
    expect(host.textContent).toContain("export function ok()");

    // Sticky file filter narrows continuous stream cleanly.
    const filterInput = host.querySelector<HTMLInputElement>('input[aria-label="筛选改动文件"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(filterInput, "utils");
      filterInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(host.querySelectorAll("[data-diff-file-section]")).toHaveLength(1);
    expect(host.querySelector('[data-diff-file-section="src/utils.ts"]')).not.toBeNull();

    // Clicking a single file in the sidebar filters to single-file mode; clicking All restores combined view.
    const fileAButton = [...host.querySelectorAll<HTMLButtonElement>("aside button")].find((b) => b.textContent?.includes("src/app.ts"))!;
    await act(async () => { fileAButton.click(); });
    expect(host.querySelector('[data-diff-scope]')?.getAttribute("data-diff-scope")).toBe("single");
    expect(host.querySelectorAll("[data-diff-file-section]")).toHaveLength(1);
    expect(host.querySelector('[data-diff-file-section="src/app.ts"]')).not.toBeNull();

    const allFilesBtn = host.querySelector<HTMLButtonElement>("[data-diff-scope-all]")!;
    await act(async () => { allFilesBtn.click(); });
    expect(host.querySelector('[data-diff-scope]')?.getAttribute("data-diff-scope")).toBe("all");
    expect(host.querySelectorAll("[data-diff-file-section]")).toHaveLength(2);
  });

  it("renders cached diff immediately via SWR cache without blanking to a spinner on revisit", async () => {
    let resolveSecond: ((res: Response) => void) | null = null;
    let callCount = 0;

    vi.stubGlobal("fetch", vi.fn(() => {
      callCount += 1;
      if (callCount === 1) {
        return Promise.resolve(Response.json({
          status: "ok",
          result: {
            task_id: "t-swr",
            kind: "ok",
            scope: "task_branch",
            truncated: false,
            reason: null,
            files: [makeFile()],
          },
        }));
      }
      return new Promise<Response>((resolve) => {
        resolveSecond = resolve;
      });
    }));

    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-swr" />);
    });
    await settle();
    expect(host.textContent).toContain("const c = 4;");

    // Unmount and remount for the same taskId while revalidation fetch is still pending.
    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-swr" />);
    });

    // Cached diff renders on frame 0 with zero loading spinner.
    expect(host.textContent).toContain("const c = 4;");
    expect(host.textContent).not.toContain("正在读取代码改动");

    // Resolve background revalidation with updated patch.
    await act(async () => {
      resolveSecond?.(Response.json({
        status: "ok",
        result: {
          task_id: "t-swr",
          kind: "ok",
          scope: "task_branch",
          truncated: false,
          reason: null,
          files: [makeFile({ patch: `${SAMPLE_PATCH}+const swrUpdated = true;\n` })],
        },
      }));
    });
    await settle();
    expect(host.textContent).toContain("const swrUpdated = true;");
  });

  it("persists unsent line draftBody and staged comments in sessionStorage across task switches", async () => {
    vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as { task_id?: string } : {};
      return Response.json({
        status: "ok",
        result: {
          task_id: body.task_id ?? "t-draft",
          kind: "ok",
          scope: "task_branch",
          truncated: false,
          reason: null,
          files: [makeFile()],
        },
      });
    }));

    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-draft" />);
    });
    await settle();

    // Save one staged comment on line 2.
    const addLine2 = host.querySelector<HTMLButtonElement>('button[aria-label="在 src/app.ts 第 2 行添加评审意见"]')!;
    await act(async () => { addLine2.click(); });
    let textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入行级评审意见"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "已暂存意见");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "保存意见")!;
    await act(async () => { saveBtn.click(); });
    expect(window.sessionStorage.getItem(diffCommentsStorageKey("t-draft"))).toContain("已暂存意见");

    // Start typing an unsent draft on line 3 without clicking Save.
    const addLine3 = host.querySelector<HTMLButtonElement>('button[aria-label="在 src/app.ts 第 3 行添加评审意见"]')!;
    await act(async () => { addLine3.click(); });
    textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入行级评审意见"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "未提交草稿内容");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(window.sessionStorage.getItem(diffDraftStorageKey("t-draft", "src/app.ts", "new", 3))).toBe("未提交草稿内容");

    // Old and new side drafts on the same line number use distinct storage keys and never collide.
    expect(diffDraftStorageKey("t-draft", "src/app.ts", "old", 2)).not.toBe(
      diffDraftStorageKey("t-draft", "src/app.ts", "new", 2),
    );

    // Pressing Escape while composing (IME) does not close the editor; normal Escape closes while preserving draft.
    const composingEsc = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    Object.defineProperty(composingEsc, "isComposing", { value: true });
    await act(async () => { textarea.dispatchEvent(composingEsc); });
    expect(host.querySelector('textarea[aria-label="输入行级评审意见"]')).not.toBeNull();

    // Switch to another task, then switch back to t-draft.
    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-other" />);
    });
    await settle();
    expect(host.textContent).not.toContain("已暂存意见");

    await act(async () => {
      root.render(<WorkDiffViewer taskId="t-draft" />);
    });
    await settle();

    // Both the staged comment AND the unsent in-progress draftBody are restored cleanly.
    expect(host.textContent).toContain("已暂存 1 条行级评审意见");
    const restoredTextarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入行级评审意见"]')!;
    expect(restoredTextarea).not.toBeNull();
    expect(restoredTextarea.value).toBe("未提交草稿内容");

    // Normal Escape closes the inline editor safely WITHOUT erasing the persisted line draft.
    await act(async () => {
      restoredTextarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector('textarea[aria-label="输入行级评审意见"]')).toBeNull();
    expect(window.sessionStorage.getItem(diffDraftStorageKey("t-draft", "src/app.ts", "new", 3))).toBe("未提交草稿内容");
  });
});
