// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  formatBatchPrAutofixPrompt,
  formatDraftCommitPrPrompt,
  formatFailingCheckPrompt,
  formatReviewCommentPrompt,
  isBlockedClientPath,
  WorkGitPrPanel,
} from "@/components/work-git-pr-panel";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 8; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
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
  vi.unstubAllGlobals();
});

describe("WorkGitPrPanel helpers", () => {
  it("identifies secret and lock file paths", () => {
    expect(isBlockedClientPath(".env")).toBe(true);
    expect(isBlockedClientPath("config/.env.production")).toBe(true);
    expect(isBlockedClientPath("certs/key.pem")).toBe(true);
    expect(isBlockedClientPath("uv.lock")).toBe(true);
    expect(isBlockedClientPath("src/app.tsx")).toBe(false);
  });

  it("formats failing check, review comment, and draft prompts cleanly", () => {
    const pr = {
      number: 99,
      url: "https://github.com/acme/demo/pull/99",
      title: "feat: panel",
      state: "OPEN",
      merge_state_status: "UNSTABLE",
      head_ref: "feat/panel",
      base_ref: "main",
    };
    const checkPrompt = formatFailingCheckPrompt(
      {
        name: "pytest",
        state: "FAILURE",
        bucket: "fail",
        link: "https://github.com/acme/demo/actions/runs/123",
        description: "1 test failed",
        log_snippet: "AssertionError: boom",
      },
      pr,
    );
    expect(checkPrompt).toContain("`pytest`");
    expect(checkPrompt).toContain("AssertionError: boom");
    expect(checkPrompt).toContain("#99");

    const reviewPrompt = formatReviewCommentPrompt(
      {
        id: "r1",
        author: "alice",
        body: "Please check edge case.",
        path: "src/app.ts",
        line: 42,
        state: "CHANGES_REQUESTED",
        url: null,
        created_at: null,
        resolved: false,
      },
      pr,
    );
    expect(reviewPrompt).toContain("@alice");
    expect(reviewPrompt).toContain("`src/app.ts` (L42)");
    expect(reviewPrompt).toContain("Please check edge case.");

    const draftPrompt = formatDraftCommitPrPrompt("feat/panel", [
      { path: "src/app.ts", status: "modified", staged: false },
    ]);
    expect(draftPrompt).toContain("feat/panel");
    expect(draftPrompt).toContain("src/app.ts");
  });

  it("consolidates and deduplicates failing checks and unresolved review comments with log tail truncation", () => {
    const pr = {
      number: 77,
      url: "https://github.com/acme/demo/pull/77",
      title: "feat: batch autofix",
      state: "OPEN",
      merge_state_status: "UNSTABLE",
      head_ref: "feat/batch",
      base_ref: "main",
    };
    const longLog = `${"x".repeat(2000)}TAIL_MARKER_123`;
    const prompt = formatBatchPrAutofixPrompt(
      [
        {
          name: "pytest",
          state: "FAILURE",
          bucket: "fail",
          link: "https://github.com/acme/demo/actions/runs/1",
          description: "2 failed",
          log_snippet: longLog,
        },
        {
          name: "pytest",
          state: "FAILURE",
          bucket: "fail",
          link: "https://github.com/acme/demo/actions/runs/1",
          description: "duplicate",
          log_snippet: longLog,
        },
        {
          name: "lint",
          state: "SUCCESS",
          bucket: "pass",
          link: null,
          description: "ok",
          log_snippet: null,
        },
      ],
      [
        {
          id: "c-1",
          author: "alice",
          body: "Fix null handling.",
          path: "src/a.ts",
          line: 10,
          state: "CHANGES_REQUESTED",
          url: "https://github.com/acme/demo/pull/77#r1",
          created_at: null,
          resolved: false,
        },
        {
          id: "c-1",
          author: "alice",
          body: "Fix null handling.",
          path: "src/a.ts",
          line: 10,
          state: "CHANGES_REQUESTED",
          url: "https://github.com/acme/demo/pull/77#r1",
          created_at: null,
          resolved: false,
        },
        {
          id: "c-resolved",
          author: "bob",
          body: "Already fixed.",
          path: "src/b.ts",
          line: 2,
          state: "COMMENTED",
          url: null,
          created_at: null,
          resolved: true,
        },
      ],
      pr,
    );
    expect(prompt).toContain("#77");
    expect(prompt).toContain("失败的 CI 检查（1）");
    expect(prompt).toContain("未解决的评审意见（1）");
    expect(prompt).toContain("TAIL_MARKER_123");
    expect(prompt).toContain("... (truncated)");
    expect(prompt).toContain("`src/a.ts:10`");
    expect(prompt).not.toContain("Already fixed.");
    expect(prompt).not.toContain("`lint`");

    const enPrompt = formatBatchPrAutofixPrompt(
      [{ name: "vitest", state: "FAILURE", bucket: "fail", link: null, description: "", log_snippet: "boom" }],
      [],
      pr,
      "en",
    );
    expect(enPrompt).toContain("Failing CI Checks (1)");
    expect(enPrompt).toContain("`vitest`");
  });
});

describe("WorkGitPrPanel", () => {
  it("renders git status, pre-checks non-secret files, commits explicitly, and dispatches failing CI & review comments to agent", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url: String(url), body });

      if (String(url).includes("/tasks/git_status")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            branch: "feat/git-pr",
            base_branch: "main",
            ahead: 2,
            behind: 0,
            files: [
              { path: "src/app.ts", status: "modified", staged: true },
              { path: ".env", status: "untracked", staged: false },
            ],
            commits: [
              { sha: "1234567890abcdef", subject: "feat: initial work", author: "Dev", at: "2026-12-15T00:00:00Z" },
            ],
            reason: null,
          },
        });
      }
      if (String(url).includes("/tasks/git_commit_push")) {
        return Response.json({
          status: "ok",
          result: {
            ok: true,
            commit_sha: "abcdef1234567890",
            branch: "feat/git-pr",
            pushed: true,
            error: null,
          },
        });
      }
      if (String(url).includes("/tasks/pr_status")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-1",
            kind: "ok",
            pr: {
              number: 42,
              url: "https://github.com/acme/demo/pull/42",
              title: "feat: workbench git & pr",
              state: "OPEN",
              merge_state_status: "UNSTABLE",
              head_ref: "feat/git-pr",
              base_ref: "main",
            },
            checks: [
              {
                name: "pytest",
                state: "FAILURE",
                bucket: "fail",
                link: "https://github.com/acme/demo/actions/runs/9001",
                description: "2 failed",
                log_snippet: "FAILED test_edge",
              },
              {
                name: "build",
                state: "SUCCESS",
                bucket: "pass",
                link: null,
                description: "ok",
                log_snippet: null,
              },
            ],
            review_comments: [
              {
                id: "c-1",
                author: "bob",
                body: "Handle empty list cleanly.",
                path: "src/app.ts",
                line: 18,
                state: "CHANGES_REQUESTED",
                url: "https://github.com/acme/demo/pull/42#r1",
                created_at: "2026-12-15T01:00:00Z",
                resolved: false,
              },
            ],
            reason: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const sentPrompts: string[] = [];
    const onSentToAgent = vi.fn();

    await act(async () => {
      root.render(
        <WorkGitPrPanel
          taskId="t-1"
          onSendToAgent={async (prompt) => {
            sentPrompts.push(prompt);
          }}
          onSentToAgent={onSentToAgent}
        />,
      );
    });
    await settle();

    // Branch & files rendered; .env is unchecked & disabled while src/app.ts is checked.
    expect(host.textContent).toContain("feat/git-pr");
    expect(host.textContent).toContain("↑2 ↓0");
    const appBox = host.querySelector<HTMLInputElement>('input[aria-label="选择文件 src/app.ts"]')!;
    const envBox = host.querySelector<HTMLInputElement>('input[aria-label="选择文件 .env"]')!;
    expect(appBox.checked).toBe(true);
    expect(envBox.checked).toBe(false);
    expect(envBox.disabled).toBe(true);

    // Fill commit message and click "提交并推送".
    const msgInput = host.querySelector<HTMLInputElement>('input[aria-label="提交说明"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(msgInput, "feat: commit app.ts");
      msgInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const commitPushBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("提交并推送"))!;
    await act(async () => {
      commitPushBtn.click();
    });
    await settle();

    const commitCall = calls.find((c) => c.url.includes("/tasks/git_commit_push"));
    expect(commitCall?.body).toEqual({
      task_id: "t-1",
      paths: ["src/app.ts"],
      message: "feat: commit app.ts",
      push: true,
    });

    // Click "交给智能体修复" on failing CI check and on review comment.
    const fixButtons = [...host.querySelectorAll("button")].filter((b) => b.textContent?.includes("交给智能体修复"));
    expect(fixButtons).toHaveLength(2);

    await act(async () => {
      fixButtons[0].click();
    });
    await settle();
    expect(sentPrompts[0]).toContain("`pytest`");
    expect(sentPrompts[0]).toContain("FAILED test_edge");

    await act(async () => {
      fixButtons[1].click();
    });
    await settle();
    expect(sentPrompts[1]).toContain("@bob");
    expect(sentPrompts[1]).toContain("src/app.ts");
    expect(sentPrompts[1]).toContain("Handle empty list cleanly.");
    expect(onSentToAgent).toHaveBeenCalledTimes(2);
  });

  it("renders the PR creation form when no PR exists and calls tasks/pr_create", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url: String(url), body });

      if (String(url).includes("/tasks/git_status")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-2",
            kind: "ok",
            branch: "feat/new-pr",
            base_branch: "main",
            ahead: 1,
            behind: 0,
            files: [],
            commits: [],
            reason: null,
          },
        });
      }
      if (String(url).includes("/tasks/pr_status")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-2",
            kind: "no_pr",
            pr: null,
            checks: [],
            review_comments: [],
            reason: "no_pr_for_branch",
          },
        });
      }
      if (String(url).includes("/tasks/pr_create")) {
        return Response.json({
          status: "ok",
          result: {
            ok: true,
            url: "https://github.com/acme/demo/pull/101",
            number: 101,
            error: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    await act(async () => {
      root.render(<WorkGitPrPanel taskId="t-2" />);
    });
    await settle();

    const titleInput = host.querySelector<HTMLInputElement>('input[aria-label="PR 标题"]')!;
    const bodyInput = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="PR 描述"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(titleInput, "feat: add pr loop");
      titleInput.dispatchEvent(new Event("input", { bubbles: true }));
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(bodyInput, "## Goal\nShip it.");
      bodyInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const createBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("创建 PR"))!;
    await act(async () => {
      createBtn.click();
    });
    await settle();

    const createCall = calls.find((c) => c.url.includes("/tasks/pr_create"));
    expect(createCall?.body).toEqual({
      task_id: "t-2",
      title: "feat: add pr loop",
      body: "## Goal\nShip it.",
      draft: false,
      push_first: true,
    });
    expect(host.textContent).toContain("已创建 PR #101");
  });

  it("renders prominent 1-click Auto-Fix All button, dispatches steer when replying & steerable, and localizes in EN", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (String(url).includes("/tasks/git_status")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-3",
            kind: "ok",
            branch: "feat/autofix",
            base_branch: "main",
            ahead: 1,
            behind: 0,
            files: [],
            commits: [],
            reason: null,
          },
        });
      }
      if (String(url).includes("/tasks/pr_status")) {
        return Response.json({
          status: "ok",
          result: {
            task_id: "t-3",
            kind: "ok",
            pr: {
              number: 55,
              url: "https://github.com/acme/demo/pull/55",
              title: "feat: autofix test",
              state: "OPEN",
              merge_state_status: "UNSTABLE",
              head_ref: "feat/autofix",
              base_ref: "main",
            },
            checks: [
              { name: "pytest", state: "FAILURE", bucket: "fail", link: "https://ci/1", description: "failed", log_snippet: "AssertionError" },
              { name: "vitest", state: "FAILURE", bucket: "fail", link: "https://ci/2", description: "failed", log_snippet: "ExpectError" },
            ],
            review_comments: [
              {
                id: "rc-1",
                author: "carol",
                body: "Add boundary check.",
                path: "src/util.ts",
                line: 9,
                state: "CHANGES_REQUESTED",
                url: null,
                created_at: null,
                resolved: false,
              },
            ],
            reason: null,
          },
        });
      }
      return Response.json({ status: "ok", result: {} });
    }));

    const dispatched: { prompt: string; opts?: { delivery?: string } }[] = [];
    await act(async () => {
      root.render(
        <WorkGitPrPanel
          taskId="t-3"
          replying
          canSteer
          onSendToAgent={async (prompt, opts) => {
            dispatched.push({ prompt, opts });
          }}
        />,
      );
    });
    await settle();

    const autofixBtn = host.querySelector<HTMLButtonElement>("[data-pr-autofix-all]")!;
    expect(autofixBtn).toBeTruthy();
    expect(autofixBtn.textContent).toContain("一键自愈修复 (3)");

    await act(async () => { autofixBtn.click(); });
    await settle();

    expect(dispatched).toHaveLength(1);
    expect(dispatched[0].opts).toEqual({ delivery: "steer" });
    expect(dispatched[0].prompt).toContain("`pytest`");
    expect(dispatched[0].prompt).toContain("`vitest`");
    expect(dispatched[0].prompt).toContain("@carol");
    expect(host.textContent).toContain("已中途并入 3 项自愈修复任务");

    // Switching locale to EN localizes header button and panel copy reactively.
    act(() => { applyLocale("en"); });
    await settle();
    expect(host.querySelector<HTMLButtonElement>("[data-pr-autofix-all]")?.textContent).toContain("Auto-Fix All (3)");
    expect(host.textContent).toContain("Git & PR Loop");
    expect(host.textContent).toContain("Unresolved Review Comments (1)");
  });
});
