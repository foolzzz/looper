import http from "node:http";
import type { IpcMain, WebContents } from "electron";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  fetchWorktreeDiffSummary,
  registerWorkbenchIpc,
  sendWorkbenchQuickSteer,
} from "./ipc-workbench";

const servers: http.Server[] = [];

async function startMockServer(
  handler: http.RequestListener,
): Promise<{ url: string; server: http.Server }> {
  const server = http.createServer(handler);
  servers.push(server);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") {
    throw new Error("Expected numeric listen port");
  }
  return { url: `http://127.0.0.1:${addr.port}`, server };
}

function readJsonBody(req: http.IncomingMessage): Promise<Record<string, unknown>> {
  return new Promise((resolve) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer | string) => {
      chunks.push(typeof c === "string" ? Buffer.from(c) : c);
    });
    req.on("end", () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>);
      } catch {
        resolve({});
      }
    });
  });
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

describe("ipc-workbench", () => {
  it("fetches worktree diff summary with changed-file count and open comments", async () => {
    let receivedBody: Record<string, unknown> = {};
    const { url } = await startMockServer(async (req, res) => {
      expect(req.url).toBe("/api/v1/worktree_diff/files");
      expect(req.headers.authorization).toBe("Bearer op-secret");
      receivedBody = await readJsonBody(req);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          status: "ok",
          result: {
            worktree_key: "/tmp/wt-feature",
            branch: "codex/v220-track-c-desktop",
            base_ref: "origin/main",
            head_sha: "63ca1f39",
            truncated: false,
            total_additions: 42,
            total_deletions: 7,
            files: [
              {
                path: "desktop/src/main/sse-client.ts",
                old_path: null,
                status: "M",
                staged: false,
                additions: 30,
                deletions: 5,
                binary: false,
                truncated: false,
                open_comment_count: 2,
              },
              {
                path: "desktop/src/main/ipc-workbench.ts",
                old_path: null,
                status: "A",
                staged: false,
                additions: 12,
                deletions: 2,
                binary: false,
                truncated: false,
                open_comment_count: 1,
              },
            ],
          },
        }),
      );
    });

    const summary = await fetchWorktreeDiffSummary(
      { baseUrl: url, bearerToken: "op-secret" },
      { worktreeKey: "/tmp/wt-feature", includeUntracked: true, limit: 100 },
    );

    expect(receivedBody).toEqual({
      worktree_key: "/tmp/wt-feature",
      include_untracked: true,
      limit: 100,
    });
    expect(summary).toMatchObject({
      ok: true,
      supported: true,
      enabled: true,
      worktreeKey: "/tmp/wt-feature",
      branch: "codex/v220-track-c-desktop",
      fileCount: 2,
      openCommentCount: 3,
      totalAdditions: 42,
      totalDeletions: 7,
      truncated: false,
    });
    expect(summary.files[0].path).toBe("desktop/src/main/sse-client.ts");
  });

  it("fails closed gracefully when workbench.worktree_diff.enabled is false (403 feature_disabled)", async () => {
    const { url } = await startMockServer((_req, res) => {
      res.writeHead(403, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          status: "error",
          error: {
            code: "FORBIDDEN",
            reason: "feature_disabled",
            message: "worktree_diff is disabled",
          },
        }),
      );
    });

    const summary = await fetchWorktreeDiffSummary(
      { baseUrl: url, bearerToken: "op-secret" },
      { worktreeKey: "/tmp/wt-disabled" },
    );

    expect(summary).toMatchObject({
      ok: true,
      supported: true,
      enabled: false,
      worktreeKey: "/tmp/wt-disabled",
      fileCount: 0,
      files: [],
      reason: "feature_disabled",
    });
  });

  it("degrades cleanly on older servers returning 404 for worktree_diff/files", async () => {
    const { url } = await startMockServer((_req, res) => {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "error", error: { code: "NOT_FOUND", message: "Not found" } }));
    });

    const summary = await fetchWorktreeDiffSummary(
      { baseUrl: url },
      { worktreeKey: "/tmp/wt-old" },
    );

    expect(summary).toMatchObject({
      ok: true,
      supported: false,
      enabled: false,
      fileCount: 0,
    });
  });

  it("sends mid-turn quick steer and reports steer vs queued fallback_reason", async () => {
    let callCount = 0;
    const seenPayloads: Array<Record<string, unknown>> = [];

    const { url } = await startMockServer(async (req, res) => {
      callCount += 1;
      expect(req.url).toBe("/api/v1/live_workers/send");
      seenPayloads.push(await readJsonBody(req));
      res.writeHead(200, { "Content-Type": "application/json" });
      if (callCount === 1) {
        res.end(
          JSON.stringify({
            status: "ok",
            result: {
              task_id: "task-1",
              to: "lw-1",
              matched_dispatches: ["lw-1"],
              delivery_mode: "steer",
              fallback_reason: null,
              interrupt_status: "steered",
              message_id: 101,
            },
          }),
        );
      } else {
        res.end(
          JSON.stringify({
            status: "ok",
            result: {
              task_id: "*",
              to: "lw-2",
              matched_dispatches: ["lw-2"],
              delivery_mode: "queued",
              fallback_reason: "runtime_no_mid_turn_input",
              interrupt_status: "queued_after_turn",
              message_id: 102,
            },
          }),
        );
      }
    });

    const first = await sendWorkbenchQuickSteer(
      { baseUrl: url, bearerToken: "op-secret" },
      { taskId: "task-1", dispatchId: "lw-1", body: "Please add edge-case tests" },
    );
    expect(seenPayloads[0]).toEqual({
      task_id: "task-1",
      to: "lw-1",
      body: "Please add edge-case tests",
      delivery: "steer",
      interrupt: false,
    });
    expect(first).toEqual({
      ok: true,
      supported: true,
      deliveryMode: "steer",
      fallbackReason: null,
      interruptStatus: "steered",
      matchedDispatches: ["lw-1"],
      messageId: 101,
    });

    const second = await sendWorkbenchQuickSteer(
      { baseUrl: url, bearerToken: "op-secret" },
      { dispatchId: "lw-2", body: "Check error branch" },
    );
    expect(seenPayloads[1]).toEqual({
      task_id: "*",
      to: "lw-2",
      body: "Check error branch",
      delivery: "steer",
      interrupt: false,
    });
    expect(second).toEqual({
      ok: true,
      supported: true,
      deliveryMode: "queued",
      fallbackReason: "runtime_no_mid_turn_input",
      interruptStatus: "queued_after_turn",
      matchedDispatches: ["lw-2"],
      messageId: 102,
    });
  });

  it("enforces trusted sender checks and dispatches jump-to-diff / focus-pane / command-palette", async () => {
    const handlers = new Map<string, (event: { sender: WebContents }, ...args: unknown[]) => unknown>();
    const fakeIpcMain: Pick<IpcMain, "handle"> = {
      handle: (channel, listener) => {
        handlers.set(channel, listener as (event: { sender: WebContents }, ...args: unknown[]) => unknown);
      },
    };
    const trustedSender = { id: 1 } as WebContents;
    const untrustedSender = { id: 2 } as WebContents;

    const onOpenCommandPalette = vi.fn();
    const onFocusPane = vi.fn();
    const onJumpToWorktreeDiff = vi.fn();

    registerWorkbenchIpc({
      ipcMain: fakeIpcMain,
      isTrustedShellSender: (s) => s === trustedSender,
      getActiveServerAuthParams: async () => ({ baseUrl: "http://127.0.0.1:8767" }),
      onOpenCommandPalette,
      onFocusPane,
      onJumpToWorktreeDiff,
    });

    await expect(
      handlers.get("workbench:worktree-diff-summary")!({ sender: untrustedSender }, { worktreeKey: "/tmp/wt" }),
    ).rejects.toThrow("Unauthorized sender");

    const jumpRes = handlers.get("workbench:jump-to-diff")!(
      { sender: trustedSender },
      { worktreeKey: "/tmp/wt-1", dispatchId: "lw-1", routeHash: "#work/task/t-1" },
    );
    expect(jumpRes).toEqual({ ok: true });
    expect(onJumpToWorktreeDiff).toHaveBeenCalledWith({
      worktreeKey: "/tmp/wt-1",
      dispatchId: "lw-1",
      filePath: null,
      routeHash: "#work/task/t-1",
    });

    expect(handlers.get("workbench:open-command-palette")!({ sender: trustedSender })).toEqual({ ok: true });
    expect(onOpenCommandPalette).toHaveBeenCalledTimes(1);

    expect(
      handlers.get("workbench:focus-pane")!({ sender: trustedSender }, { pane: "diff", toggle: true }),
    ).toEqual({ ok: true });
    expect(onFocusPane).toHaveBeenCalledWith({ pane: "diff", toggle: true });

    expect(
      handlers.get("workbench:focus-pane")!({ sender: trustedSender }, { pane: "invalid" }),
    ).toEqual({ ok: false, error: "Invalid workbench pane" });
  });
});
