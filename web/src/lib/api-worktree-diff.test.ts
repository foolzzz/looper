// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createWorktreeDiffComment,
  fetchWorktreeDiffFilePatch,
  fetchWorktreeDiffFiles,
  injectWorktreeDiffComments,
  isWorktreeDiffDisabledError,
  listWorktreeDiffComments,
  updateWorktreeDiffComment,
} from "@/lib/api-worktree-diff";
import { V1Error } from "@/lib/v1";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("api-worktree-diff", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("calls all 6 /api/v1/worktree_diff/* endpoints with exact frozen schemas", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/worktree_diff/files")) {
        return jsonResponse({
          status: "ok",
          result: {
            worktree_key: "wt_1",
            branch: "codex/demo",
            base_ref: "origin/main",
            head_sha: "abc1234",
            files: [
              {
                path: "src/app.ts",
                old_path: null,
                status: "modified",
                additions: 4,
                deletions: 1,
                binary: false,
                truncated: false,
                open_comment_count: 1,
              },
            ],
            truncated: false,
            total_additions: 4,
            total_deletions: 1,
          },
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/file_patch")) {
        return jsonResponse({
          status: "ok",
          result: {
            worktree_key: "wt_1",
            file_path: "src/app.ts",
            status: "modified",
            binary: false,
            truncated: false,
            truncation_reason: null,
            byte_size: 120,
            additions: 1,
            deletions: 0,
            patch: "@@ -1,1 +1,2 @@\n const a = 1;\n+const b = 2;\n",
            hunks: [
              {
                header: "@@ -1,1 +1,2 @@",
                old_start: 1,
                old_count: 1,
                new_start: 1,
                new_count: 2,
                lines: [
                  { kind: "context", old_line: 1, new_line: 1, text: "const a = 1;" },
                  { kind: "add", old_line: null, new_line: 2, text: "const b = 2;" },
                ],
              },
            ],
          },
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comment_create")) {
        return jsonResponse({
          status: "ok",
          result: {
            comment: {
              comment_id: "wdc_111111111111",
              worktree_key: "wt_1",
              file_path: "src/app.ts",
              line_start: 2,
              line_end: 2,
              side: "new",
              body: "Rename b to count",
              code_excerpt: "const b = 2;",
              status: "open",
              session_key: null,
              injected_run_id: null,
              injected_at: null,
              created_by: "operator",
              created_at: "2026-12-31T00:00:00Z",
              updated_at: "2026-12-31T00:00:00Z",
            },
          },
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comment_list")) {
        return jsonResponse({
          status: "ok",
          result: {
            comments: [],
            open_count: 0,
          },
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comment_update")) {
        return jsonResponse({
          status: "ok",
          result: {
            comment: {
              comment_id: "wdc_111111111111",
              worktree_key: "wt_1",
              file_path: "src/app.ts",
              line_start: 2,
              line_end: 2,
              side: "new",
              body: "Rename b to count",
              code_excerpt: "const b = 2;",
              status: "resolved",
              session_key: null,
              injected_run_id: null,
              injected_at: null,
              created_by: "operator",
              created_at: "2026-12-31T00:00:00Z",
              updated_at: "2026-12-31T00:00:01Z",
            },
          },
        });
      }
      if (url.endsWith("/api/v1/worktree_diff/comments_inject")) {
        return jsonResponse({
          status: "ok",
          result: {
            injected_count: 1,
            comment_ids: ["wdc_111111111111"],
            injected_run_id: "wdr_abcdef123456",
            delivery_channel: "live_worker",
            delivery_mode: "steer",
            target_dispatch_id: "disp_1",
            target_session_key: "sess_1",
            message_preview: "Rename b to count",
          },
        });
      }
      return jsonResponse({ ok: false, error: { code: "NOT_FOUND", message: "missing" } }, 404);
    });

    const files = await fetchWorktreeDiffFiles({ worktree_key: "wt_1" });
    expect(files.branch).toBe("codex/demo");
    expect(files.files).toHaveLength(1);

    const patch = await fetchWorktreeDiffFilePatch({ worktree_key: "wt_1", file_path: "src/app.ts" });
    expect(patch.hunks).toHaveLength(1);
    expect(patch.hunks[0].lines[1].kind).toBe("add");

    const created = await createWorktreeDiffComment({
      worktree_key: "wt_1",
      file_path: "src/app.ts",
      line_start: 2,
      side: "new",
      body: "Rename b to count",
    });
    expect(created.comment_id).toBe("wdc_111111111111");

    const listed = await listWorktreeDiffComments({ worktree_key: "wt_1" });
    expect(listed.open_count).toBe(0);

    const updated = await updateWorktreeDiffComment({ comment_id: "wdc_111111111111", status: "resolved" });
    expect(updated.status).toBe("resolved");

    const injected = await injectWorktreeDiffComments({ worktree_key: "wt_1", delivery: "steer" });
    expect(injected.injected_count).toBe(1);
    expect(injected.delivery_mode).toBe("steer");
    expect(fetchSpy).toHaveBeenCalledTimes(6);
  });

  it("identifies fail-closed 403/404 feature disabled errors cleanly", () => {
    expect(isWorktreeDiffDisabledError(new V1Error(403, "FORBIDDEN", "feature_disabled"))).toBe(true);
    expect(isWorktreeDiffDisabledError(new V1Error(404, "NOT_FOUND", "unknown operation"))).toBe(true);
    expect(isWorktreeDiffDisabledError(new V1Error(500, "INTERNAL", "db down"))).toBe(false);
  });
});
