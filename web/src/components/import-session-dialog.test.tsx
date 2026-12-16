// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ImportSessionDialog } from "@/components/import-session-dialog";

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
  window.localStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("ImportSessionDialog", () => {
  it("lists local CLI sessions across providers, flags removed paths, and imports or opens existing sessions", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url: String(url), body });

        if (String(url).endsWith("/api/v1/session_import/list")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              result: {
                sessions: [
                  {
                    provider: "codex",
                    provider_label: "Codex",
                    external_id: "019b1234-5678-7abc-8def-1234567890ab",
                    title: "Fix scroll bounce bug",
                    first_prompt_preview: "Fix the scroll bounce bug on macOS",
                    last_prompt_preview: "Fix the scroll bounce bug on macOS",
                    cwd: "/work/removed-wt",
                    cwd_exists: false,
                    git_branch: "codex/fix-scroll",
                    matched_project_id: null,
                    matched_project_name: null,
                    estimated_messages: 4,
                    last_activity_at: "2026-12-15T09:00:00Z",
                    file_size_bytes: 2048,
                    imported_session_id: null,
                  },
                  {
                    provider: "claude-code",
                    provider_label: "Claude Code",
                    external_id: "11111111-2222-3333-4444-555555555555",
                    title: "Already imported thread",
                    first_prompt_preview: "Review API design",
                    last_prompt_preview: "Looks good",
                    cwd: "/work/alpha",
                    cwd_exists: true,
                    git_branch: "main",
                    matched_project_id: "proj-alpha",
                    matched_project_name: "Alpha",
                    estimated_messages: 12,
                    last_activity_at: "2026-12-15T10:00:00Z",
                    file_size_bytes: 8192,
                    imported_session_id: "op-existing-1",
                  },
                ],
                provider_counts: {
                  "claude-code": 1,
                  codex: 1,
                  agy: 0,
                  pi: 0,
                  grok: 0,
                },
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }

        if (String(url).endsWith("/api/v1/session_import/import_session")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              result: {
                session_id: "op-new-imported-1",
                manager: "manager",
                title: "Fix scroll bounce bug",
                imported_count: 4,
                already_imported: false,
                cwd: "/work/removed-wt",
                cwd_exists: false,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }

        return new Response("{}", { status: 404 });
      }),
    );

    const onClose = vi.fn();
    const onImported = vi.fn();

    act(() => {
      root.render(
        <ImportSessionDialog
          open={true}
          preferredProjectId="proj-alpha"
          onClose={onClose}
          onImported={onImported}
        />,
      );
    });
    await settle();

    const dialog = document.body.querySelector("[data-import-session-dialog]");
    expect(dialog).not.toBeNull();
    expect(dialog?.textContent).toContain("Fix scroll bounce bug");
    expect(dialog?.textContent).toContain("原目录已删除");
    expect(dialog?.textContent).toContain("Already imported thread");
    expect(dialog?.textContent).toContain("已导入");

    // Clicking "打开" on an already imported session jumps straight to it without calling import_session
    const existingRow = document.body.querySelector(
      '[data-importable-session="claude-code:11111111-2222-3333-4444-555555555555"]',
    );
    const openBtn = existingRow?.querySelector("button");
    expect(openBtn).not.toBeNull();
    act(() => {
      openBtn?.click();
    });
    await settle();
    expect(onImported).toHaveBeenCalledWith("manager", "op-existing-1");
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(calls.some((c) => c.url.endsWith("/import_session"))).toBe(false);

    // Clicking "导入" on a fresh Codex session calls import_session and navigates to the new thread
    onImported.mockClear();
    onClose.mockClear();
    const codexRow = document.body.querySelector(
      '[data-importable-session="codex:019b1234-5678-7abc-8def-1234567890ab"]',
    );
    const importBtn = codexRow?.querySelector("button");
    expect(importBtn).not.toBeNull();
    await act(async () => {
      importBtn?.click();
    });
    await settle();

    const impCall = calls.find((c) => c.url.endsWith("/api/v1/session_import/import_session"));
    expect(impCall?.body).toEqual({
      provider: "codex",
      external_id: "019b1234-5678-7abc-8def-1234567890ab",
      manager: "manager",
    });
    expect(onImported).toHaveBeenCalledWith("manager", "op-new-imported-1");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("filters by provider pill and project scope", async () => {
    const listPayloads: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        listPayloads.push(body);
        return new Response(
          JSON.stringify({ status: "ok", result: { sessions: [], provider_counts: { codex: 2, agy: 1 } } }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }),
    );

    act(() => {
      root.render(
        <ImportSessionDialog
          open={true}
          preferredProjectId="proj-alpha"
          onClose={() => {}}
          onImported={() => {}}
        />,
      );
    });
    await settle();

    const dialog = document.body.querySelector("[data-import-session-dialog]") as HTMLElement;
    const buttons = [...dialog.querySelectorAll("button")];
    const codexPill = buttons.find((b) => b.textContent?.includes("Codex"));
    const projectScopeBtn = buttons.find((b) => b.textContent?.trim() === "当前项目");
    expect(codexPill).toBeDefined();
    expect(projectScopeBtn).toBeDefined();

    act(() => {
      codexPill?.click();
    });
    await settle();
    expect(listPayloads.at(-1)?.providers).toEqual(["codex"]);

    act(() => {
      projectScopeBtn?.click();
    });
    await settle();
    expect(listPayloads.at(-1)?.project_id).toBe("proj-alpha");
  });
});
