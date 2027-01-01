// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorktreeLiveDiffViewer } from "@/components/worktree-live-diff-viewer";
import { createRealtimeHub } from "@/lib/realtime-hub";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function jsonOk(result: unknown): Response {
  return new Response(JSON.stringify({ status: "ok", result }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function jsonErr(status: number, code: string, message: string): Response {
  return new Response(JSON.stringify({ status: "error", error: { code, message } }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

describe("WorktreeLiveDiffViewer", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("renders file tree badges, creates inline comment, and injects comments to active worker", async () => {
    const injectBodies: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      if (url.endsWith("/api/v1/worktree_diff/files")) {
        return jsonOk({
          worktree_key: "wt_demo",
          branch: "codex/v220",
          base_ref: "origin/main",
          head_sha: "deadbeef",
          files: [
            {
              path: "src/main.ts",
              old_path: null,
              status: "modified",
              additions: 2,
              deletions: 1,
              binary: false,
              truncated: false,
              open_comment_count: 0,
            },
            {
              path: "assets/logo.png",
              old_path: null,
              status: "added",
              additions: 0,
              deletions: 0,
              binary: true,
              truncated: false,
              open_comment_count: 0,
            },
            {
              path: "data/large.json",
              old_path: null,
              status: "modified",
              additions: 9000,
              deletions: 0,
              binary: false,
              truncated: true,
              open_comment_count: 0,
            },
          ],
          truncated: false,
          total_additions: 9002,
          total_deletions: 1,
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comment_list")) {
        return jsonOk({ comments: [], open_count: 0 });
      }
      if (url.endsWith("/api/v1/browser/annotation_list")) {
        return jsonOk({ annotations: [] });
      }
      if (url.endsWith("/api/v1/worktree_diff/file_patch")) {
        return jsonOk({
          worktree_key: "wt_demo",
          file_path: "src/main.ts",
          status: "modified",
          binary: false,
          truncated: false,
          truncation_reason: null,
          byte_size: 128,
          additions: 2,
          deletions: 1,
          patch: "",
          hunks: [
            {
              header: "@@ -1,2 +1,3 @@",
              old_start: 1,
              old_count: 2,
              new_start: 1,
              new_count: 3,
              lines: [
                { kind: "context", old_line: 1, new_line: 1, text: "export const v = 1;" },
                { kind: "del", old_line: 2, new_line: null, text: "export const x = 2;" },
                { kind: "add", old_line: null, new_line: 2, text: "export const x = 3;" },
              ],
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comment_create")) {
        return jsonOk({
          comment: {
            comment_id: "wdc_aabbccddeeff",
            worktree_key: "wt_demo",
            file_path: body.file_path,
            line_start: body.line_start,
            line_end: body.line_end ?? body.line_start,
            side: body.side,
            body: body.body,
            code_excerpt: body.code_excerpt ?? "",
            status: "open",
            session_key: null,
            injected_run_id: null,
            injected_at: null,
            created_by: "operator",
            created_at: "2026-12-31T00:00:00Z",
            updated_at: "2026-12-31T00:00:00Z",
          },
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comments_inject")) {
        injectBodies.push(body);
        return jsonOk({
          injected_count: 1,
          comment_ids: ["wdc_aabbccddeeff"],
          injected_run_id: "wdr_001122334455",
          delivery_channel: "live_worker",
          delivery_mode: "steer",
          target_dispatch_id: "disp_1",
          target_session_key: null,
          message_preview: "Use const instead",
        });
      }
      return jsonErr(404, "NOT_FOUND", "missing");
    });

    const hub = createRealtimeHub({ persistCursor: false });
    await act(async () => {
      root.render(<WorktreeLiveDiffViewer worktreeKey="wt_demo" hub={hub} />);
    });
    await settle();

    // Honest binary & truncated badges present
    expect(host.querySelector("[data-wt-diff-binary-badge]")).not.toBeNull();
    expect(host.querySelector("[data-wt-diff-truncated-badge]")).not.toBeNull();

    // Click line 2 (new side) to add comment
    const addBtn = host.querySelector<HTMLButtonElement>("[data-wt-diff-add-comment='new:2']")!;
    expect(addBtn).not.toBeNull();
    act(() => {
      addBtn.click();
    });

    const textarea = host.querySelector<HTMLTextAreaElement>("[data-wt-diff-inline-composer] textarea")!;
    expect(textarea).not.toBeNull();
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(textarea, "Use const instead");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });

    // Save comment
    const saveBtn = Array.from(
      host.querySelectorAll<HTMLButtonElement>("[data-wt-diff-inline-composer] button"),
    ).find((b) => b.textContent?.includes("Save") || b.textContent?.includes("保存"))!;
    await act(async () => {
      saveBtn.click();
    });
    await settle();

    expect(host.querySelector("[data-wt-diff-comment-id='wdc_aabbccddeeff']")?.getAttribute("data-wt-diff-comment-status")).toBe("open");

    // Sticky inject bar appears -> click send
    const injectBtn = host.querySelector<HTMLButtonElement>("[data-wt-diff-inject-btn]")!;
    expect(injectBtn).not.toBeNull();
    await act(async () => {
      injectBtn.click();
    });
    await settle();

    expect(injectBodies).toHaveLength(1);
    expect(injectBodies[0].delivery).toBe("steer");
    expect(host.querySelector("[data-wt-diff-comment-id='wdc_aabbccddeeff']")?.getAttribute("data-wt-diff-comment-status")).toBe("injected");
    hub.destroy();
  });

  it("fails closed gracefully without console errors when workbench.worktree_diff.enabled is false", async () => {
    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      jsonErr(403, "FORBIDDEN", "feature_disabled"),
    );

    const onDisabled = vi.fn();
    const hub = createRealtimeHub({ persistCursor: false });
    await act(async () => {
      root.render(
        <WorktreeLiveDiffViewer
          worktreeKey="wt_off"
          hub={hub}
          onFeatureDisabled={onDisabled}
        />,
      );
    });
    await settle();

    expect(host.querySelector("[data-worktree-diff-disabled]")).not.toBeNull();
    expect(onDisabled).toHaveBeenCalledTimes(1);
    expect(consoleErrorSpy).not.toHaveBeenCalled();
    hub.destroy();
  });
});
