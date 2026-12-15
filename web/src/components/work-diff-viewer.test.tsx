// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { buildSplitRows, formatReviewFeedback, parseUnifiedPatch, WorkDiffViewer } from "@/components/work-diff-viewer";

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

  it("formats line-level comments cleanly for agent rework", () => {
    const text = formatReviewFeedback([
      { id: "1", path: "src/app.ts", line: 2, side: "new", codeLine: "const b = 3;", body: "改为只读常量" },
    ]);
    expect(text).toContain("`src/app.ts` (L2)");
    expect(text).toContain("改为只读常量");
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
            files: [
              {
                path: "src/app.ts",
                status: "modified",
                old_path: null,
                binary: false,
                truncated: false,
                additions: 2,
                deletions: 1,
                patch: SAMPLE_PATCH,
              },
            ],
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

    // Switch to Split view and verify no crash.
    const splitBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Split"))!;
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
});
