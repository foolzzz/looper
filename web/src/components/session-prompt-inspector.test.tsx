// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SessionPromptInspector, SessionPromptInspectorDrawer } from "./session-prompt-inspector";
import * as apiSessions from "@/lib/api-sessions";

vi.mock("@/lib/api-sessions", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api-sessions")>("@/lib/api-sessions");
  return {
    ...actual,
    inspectSessionPrompt: vi.fn(),
  };
});

const mockedInspect = vi.mocked(apiSessions.inspectSessionPrompt);

const SAMPLE_SNAPSHOT: apiSessions.SessionPromptInspectResult = {
  source: "snapshot",
  session: {
    snapshot_id: "sps-1",
    session_key: "task:web:t-1",
    session_kind: "coordinator",
    task_id: "t-1",
    bot_id: "manager",
    agent_id: "manager",
    runtime_type: "agy",
    model: "gemini-3",
    delivery_mode: "first_user_prompt_prepend",
    delivery_note: "Prepended as the first text part of Turn 1 user prompt.",
    revision: 2,
    created_at: "2027-01-01T00:00:00Z",
  },
  system_prompt: {
    text: "You are Coordinator.\n\n## Bot Memory\nRemember X.",
    blob_hash: "a".repeat(64),
    char_count: 46,
    est_tokens: 12,
    sections: [
      {
        key: "base_persona",
        label: "Base Persona",
        text: "You are Coordinator.",
        blob_hash: "b".repeat(64),
        char_count: 20,
        est_tokens: 5,
        pct: 43.5,
      },
      {
        key: "bot_memory",
        label: "Bot Memory & Recall",
        text: "## Bot Memory\nRemember X.",
        blob_hash: "c".repeat(64),
        char_count: 26,
        est_tokens: 7,
        pct: 56.5,
      },
    ],
  },
  first_user_prompt: {
    text: "<context>Task goal: ship prompt inspector</context>",
    blob_hash: "d".repeat(64),
    char_count: 51,
    est_tokens: 13,
    captured: true,
  },
  available_sessions: [
    {
      session_key: "task:web:t-1",
      session_kind: "coordinator",
      label: "Coordinator",
      bot_id: "manager",
      agent_id: "manager",
      worker_id: null,
      runtime_type: "agy",
      model: "gemini-3",
      delivery_mode: "first_user_prompt_prepend",
      latest_revision: 2,
      updated_at: "2027-01-01T00:00:00Z",
    },
    {
      session_key: "worker:w-1",
      session_kind: "worker",
      label: "Worker @backend",
      bot_id: "backend",
      agent_id: "live-worker-backend",
      worker_id: "w-1",
      runtime_type: "claude-code",
      model: "claude-sonnet-4-6",
      delivery_mode: "append_system_prompt",
      latest_revision: 1,
      updated_at: "2027-01-01T00:01:00Z",
    },
  ],
  revisions: [
    {
      revision: 1,
      snapshot_id: "sps-0",
      system_prompt_char_count: 20,
      system_prompt_est_tokens: 5,
      delivery_mode: "first_user_prompt_prepend",
      created_at: "2027-01-01T00:00:00Z",
    },
    {
      revision: 2,
      snapshot_id: "sps-1",
      system_prompt_char_count: 46,
      system_prompt_est_tokens: 12,
      delivery_mode: "first_user_prompt_prepend",
      created_at: "2027-01-01T00:01:00Z",
    },
  ],
  diff: {
    from_revision: 1,
    to_revision: 2,
    unified_diff: "--- revision-1\n+++ revision-2\n+@@ -1 +1,4 @@\n+Remember X.",
    section_changes: [
      { key: "bot_memory", label: "Bot Memory & Recall", status: "added", from_chars: 0, to_chars: 26, delta_chars: 26 },
    ],
  },
  llmrec: {
    request_count: 0,
    task_id: "t-1",
    latest_request_id: null,
  },
};

describe("SessionPromptInspector", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    mockedInspect.mockReset();
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  it("renders system prompt sections, honest delivery_mode badge, raw view, first user prompt and revision diff", async () => {
    mockedInspect.mockResolvedValue(SAMPLE_SNAPSHOT);

    await act(async () => {
      root.render(<SessionPromptInspector taskId="t-1" />);
    });

    // Honest delivery_mode badge
    const badge = container.querySelector('[data-delivery-mode="first_user_prompt_prepend"]');
    expect(badge).not.toBeNull();

    // Chunked sections rendered
    expect(container.querySelector('[data-prompt-section="base_persona"]')).not.toBeNull();
    expect(container.querySelector('[data-prompt-section="bot_memory"]')).not.toBeNull();

    // No llmrec traffic -> honest note shown, no HTTP trace jump button
    expect(container.querySelector('[data-open-http-trace]')).toBeNull();

    // Toggle raw view
    const rawBtn = container.querySelector('[data-toggle-raw-system]') as HTMLButtonElement;
    await act(async () => {
      rawBtn.click();
    });
    expect(container.querySelector('[data-system-prompt-raw]')?.textContent).toContain("You are Coordinator.");

    // Switch to First User Prompt tab
    const fupTab = container.querySelector('[data-prompt-tab="first_user"]') as HTMLButtonElement;
    await act(async () => {
      fupTab.click();
    });
    expect(container.querySelector('[data-first-user-prompt-text]')?.textContent).toContain("ship prompt inspector");

    // Switch to Revision Diff tab
    const diffTab = container.querySelector('[data-prompt-tab="diff"]') as HTMLButtonElement;
    await act(async () => {
      diffTab.click();
    });
    expect(container.querySelector('[data-prompt-unified-diff]')?.textContent).toContain("Remember X.");
  });

  it("shows HTTP Trace jump button when llmrec requests exist and supports session switching", async () => {
    const onOpenTrace = vi.fn();
    mockedInspect.mockResolvedValue({
      ...SAMPLE_SNAPSHOT,
      llmrec: { request_count: 3, task_id: "t-1", latest_request_id: 99 },
    });

    await act(async () => {
      root.render(<SessionPromptInspector taskId="t-1" onOpenTrace={onOpenTrace} />);
    });

    const traceBtn = container.querySelector('[data-open-http-trace]') as HTMLButtonElement;
    expect(traceBtn).not.toBeNull();
    await act(async () => {
      traceBtn.click();
    });
    expect(onOpenTrace).toHaveBeenCalledWith(99);

    // Switch session to worker:w-1
    const select = container.querySelector('[data-prompt-session-select]') as HTMLSelectElement;
    await act(async () => {
      select.value = "worker:w-1";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(mockedInspect).toHaveBeenLastCalledWith(
      expect.objectContaining({ session_key: "worker:w-1", task_id: "t-1" }),
      expect.any(AbortSignal),
    );
  });

  it("ignores a late manual refresh response after switching revision", async () => {
    let resolveManual: ((val: typeof SAMPLE_SNAPSHOT) => void) | undefined;
    mockedInspect
      .mockResolvedValueOnce(SAMPLE_SNAPSHOT)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveManual = resolve;
          }),
      )
      .mockResolvedValueOnce({
        ...SAMPLE_SNAPSHOT,
        session: { ...SAMPLE_SNAPSHOT.session!, revision: 1 },
        system_prompt: {
          ...SAMPLE_SNAPSHOT.system_prompt,
          text: "Revision 1 prompt body",
        },
      });

    await act(async () => {
      root.render(<SessionPromptInspector taskId="t-1" />);
    });

    // Trigger manual refresh on rev 2
    const refreshBtn = container.querySelector<HTMLButtonElement>(
      'button[aria-label="刷新提示词快照"], button[aria-label="Refresh prompt snapshot"]',
    )!;
    await act(async () => {
      refreshBtn.click();
    });

    // Switch revision to 1 while manual refresh is still in flight
    const revSelect = container.querySelector<HTMLSelectElement>("[data-prompt-revision-select]")!;
    await act(async () => {
      revSelect.value = "1";
      revSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    const rawBtn = container.querySelector<HTMLButtonElement>("[data-toggle-raw-system]")!;
    await act(async () => {
      rawBtn.click();
    });
    expect(container.querySelector("[data-system-prompt-raw]")?.textContent).toContain("Revision 1 prompt body");

    // Late manual refresh for rev 2 resolves -> must be ignored!
    await act(async () => {
      resolveManual?.({
        ...SAMPLE_SNAPSHOT,
        system_prompt: { ...SAMPLE_SNAPSHOT.system_prompt, text: "Stale rev 2 body" },
      });
    });
    expect(container.querySelector("[data-system-prompt-raw]")?.textContent).toContain("Revision 1 prompt body");
    expect(container.querySelector("[data-system-prompt-raw]")?.textContent).not.toContain("Stale rev 2 body");
  });

  it("renders clean error state and drawer dialog wrapper", async () => {
    mockedInspect.mockRejectedValue(new Error("endpoint unavailable"));

    await act(async () => {
      root.render(
        <SessionPromptInspectorDrawer open onClose={vi.fn()} botId="manager" sessionKey="main" />,
      );
    });

    expect(container.querySelector('[data-session-prompt-drawer]')).not.toBeNull();
    expect(container.querySelector('[data-prompt-inspector-error]')?.textContent).toContain(
      "endpoint unavailable",
    );
  });
});
