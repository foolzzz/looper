// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CliSessionRelayBar, ImportSessionDialog } from "@/components/import-session-dialog";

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

  it("supports inline sync on already-imported sessions inside ImportSessionDialog", async () => {
    const syncPayloads: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        if (String(url).endsWith("/api/v1/session_import/list")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              result: {
                sessions: [
                  {
                    provider: "claude-code",
                    provider_label: "Claude Code",
                    external_id: "11111111-2222-3333-4444-555555555555",
                    title: "Linked thread",
                    first_prompt_preview: "Start",
                    last_prompt_preview: "Latest",
                    cwd: "/work/alpha",
                    cwd_exists: true,
                    git_branch: "main",
                    matched_project_id: "proj-alpha",
                    matched_project_name: "Alpha",
                    estimated_messages: 6,
                    last_activity_at: "2026-12-16T08:00:00Z",
                    file_size_bytes: 1024,
                    imported_session_id: "op-linked-1",
                  },
                ],
                provider_counts: { "claude-code": 1 },
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (String(url).endsWith("/api/v1/session_import/sync_session")) {
          syncPayloads.push(body);
          return new Response(
            JSON.stringify({
              status: "ok",
              result: {
                session_id: "op-linked-1",
                provider: "claude-code",
                external_id: "11111111-2222-3333-4444-555555555555",
                appended_count: 3,
                total_count: 9,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response("{}", { status: 404 });
      }),
    );

    act(() => {
      root.render(
        <ImportSessionDialog open={true} onClose={() => {}} onImported={() => {}} />,
      );
    });
    await settle();

    const syncBtn = document.body.querySelector<HTMLButtonElement>('[data-sync-imported-session="op-linked-1"]');
    expect(syncBtn).not.toBeNull();
    await act(async () => {
      syncBtn!.click();
    });
    await settle();

    expect(syncPayloads).toEqual([{ session_id: "op-linked-1" }]);
    expect(document.body.querySelector("[data-session-sync-notice]")?.textContent).toContain("3");
  });
});

describe("CliSessionRelayBar", () => {
  it("shows origin badge, syncs upstream updates, prepares CLI handoff, and opens folder in Electron", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    const openPath = vi.fn(async () => ({ ok: true }));
    (window as unknown as { looperDesktop?: { openPath?: typeof openPath } }).looperDesktop = { openPath };
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        calls.push({ url: String(url), body });
        if (String(url).endsWith("/api/v1/session_import/get_session_link")) {
          return Response.json({
            status: "ok",
            result: {
              linked: true,
              session_id: "op-relay-1",
              provider: "claude-code",
              provider_label: "Claude Code",
              external_id: "11111111-2222-3333-4444-555555555555",
              cwd: "/work/alpha",
              cwd_exists: true,
              imported_count: 2,
              upstream_total_count: 4,
              has_upstream_updates: true,
              resume_command: "claude --resume 11111111-2222-3333-4444-555555555555",
            },
          });
        }
        if (String(url).endsWith("/api/v1/session_import/sync_session")) {
          return Response.json({
            status: "ok",
            result: {
              session_id: "op-relay-1",
              provider: "claude-code",
              external_id: "11111111-2222-3333-4444-555555555555",
              appended_count: 2,
              total_count: 4,
            },
          });
        }
        if (String(url).endsWith("/api/v1/session_import/prepare_cli_handoff")) {
          const prov = String(body.provider);
          return Response.json({
            status: "ok",
            result: {
              session_id: "op-relay-1",
              provider: prov,
              provider_label: prov === "codex" ? "Codex" : "Claude Code",
              cwd: "/work/alpha",
              cwd_exists: true,
              command: prov === "codex" ? "cd /work/alpha && codex" : "cd /work/alpha && claude --resume 11111111-2222-3333-4444-555555555555",
              handoff_path: "/rt/.local/cli-handoffs/op-relay-1.md",
              handoff_prompt: "Read /rt/.local/cli-handoffs/op-relay-1.md and continue.",
              is_native_resume: prov === "claude-code",
            },
          });
        }
        return new Response("{}", { status: 404 });
      }),
    );

    const onSynced = vi.fn();
    act(() => {
      root.render(<CliSessionRelayBar sessionId="op-relay-1" projectId="proj-alpha" onSynced={onSynced} />);
    });
    await settle();

    expect(host.querySelector('[data-cli-origin-badge="claude-code"]')?.textContent).toContain("Claude Code");
    const syncBtn = host.querySelector<HTMLButtonElement>("[data-cli-sync-updates]");
    expect(syncBtn?.textContent).toContain("+2");
    await act(async () => {
      syncBtn!.click();
    });
    await settle();
    expect(onSynced).toHaveBeenCalledTimes(1);
    expect(host.querySelector("[data-cli-sync-updates]")).toBeNull();

    // Open CLI handoff popover
    const trigger = host.querySelector<HTMLButtonElement>("[data-cli-handoff-trigger]")!;
    await act(async () => {
      trigger.click();
    });
    await settle();

    expect(host.querySelector("[data-cli-handoff-command]")?.textContent).toContain("claude --resume");
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-copy-cli-command]")!.click();
    });
    expect(writeText).toHaveBeenCalledWith(
      "cd /work/alpha && claude --resume 11111111-2222-3333-4444-555555555555",
    );

    // Switch provider to Codex -> cross-CLI handoff command
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-handoff-provider="codex"]')!.click();
    });
    await settle();
    expect(host.querySelector("[data-cli-handoff-command]")?.textContent).toBe("cd /work/alpha && codex");

    // Electron folder opener
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-open-cli-folder]")!.click();
    });
    expect(openPath).toHaveBeenCalledWith("/work/alpha");
    delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  });

  it("gracefully ignores 404/403 on get_session_link while keeping CLI handoff button available", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ status: "error", error: { code: "not_found", message: "missing" } }), { status: 404 })),
    );

    act(() => {
      root.render(<CliSessionRelayBar sessionId="op-native-404" />);
    });
    await settle();

    expect(host.querySelector("[data-cli-origin-badge]")).toBeNull();
    expect(host.querySelector("[data-cli-handoff-trigger]")).not.toBeNull();
  });

  it("renders dismissible syncError alert and retries prepareCliHandoff from handoffError banner", async () => {
    let handoffAttempts = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).endsWith("/api/v1/session_import/get_session_link")) {
          return Response.json({
            status: "ok",
            result: {
              linked: true,
              session_id: "op-err-1",
              provider: "codex",
              provider_label: "Codex",
              external_id: "019b1234-5678-7abc-8def-1234567890ab",
              cwd: "/work/alpha",
              cwd_exists: true,
              imported_count: 1,
              upstream_total_count: 3,
              has_upstream_updates: true,
              resume_command: "codex resume 019b1234-5678-7abc-8def-1234567890ab",
            },
          });
        }
        if (String(url).endsWith("/api/v1/session_import/sync_session")) {
          return new Response(
            JSON.stringify({ status: "error", error: { code: "unavailable", message: "sync failed" } }),
            { status: 500, headers: { "Content-Type": "application/json" } },
          );
        }
        if (String(url).endsWith("/api/v1/session_import/prepare_cli_handoff")) {
          handoffAttempts += 1;
          if (handoffAttempts === 1) {
            return new Response(
              JSON.stringify({ status: "error", error: { code: "unavailable", message: "disk busy" } }),
              { status: 500, headers: { "Content-Type": "application/json" } },
            );
          }
          return Response.json({
            status: "ok",
            result: {
              session_id: "op-err-1",
              provider: "codex",
              provider_label: "Codex",
              cwd: "/work/alpha",
              cwd_exists: true,
              command: "cd /work/alpha && codex resume 019b1234-5678-7abc-8def-1234567890ab",
              handoff_path: "/rt/.local/cli-handoffs/op-err-1.md",
              handoff_prompt: "Read /rt/.local/cli-handoffs/op-err-1.md",
              is_native_resume: true,
            },
          });
        }
        return new Response("{}", { status: 404 });
      }),
    );

    act(() => {
      root.render(<CliSessionRelayBar sessionId="op-err-1" />);
    });
    await settle();

    // Sync failure renders dedicated dismissible alert (not status).
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-cli-sync-updates]")!.click();
    });
    await settle();
    const syncAlert = host.querySelector("[data-cli-sync-error]");
    expect(syncAlert?.getAttribute("role")).toBe("alert");
    expect(syncAlert?.textContent).toContain("sync failed");
    await act(async () => {
      syncAlert?.querySelector<HTMLButtonElement>("button")?.click();
    });
    expect(host.querySelector("[data-cli-sync-error]")).toBeNull();

    // Handoff error renders Retry button and succeeds on retry.
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-cli-handoff-trigger]")!.click();
    });
    await settle();
    expect(host.querySelector("[data-cli-handoff-error]")?.textContent).toContain("disk busy");
    const retryBtn = host.querySelector<HTMLButtonElement>("[data-cli-handoff-retry]")!;
    await act(async () => {
      retryBtn.click();
    });
    await settle();
    expect(handoffAttempts).toBe(2);
    expect(host.querySelector("[data-cli-handoff-command]")?.textContent).toContain("codex resume");
  });
});
