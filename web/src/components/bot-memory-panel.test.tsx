// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BotMemoryPanel } from "@/components/bot-memory-panel";
import * as api from "@/lib/api-bot-memories";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api-bot-memories", () => ({
  listBotMemories: vi.fn(),
  getBotMemory: vi.fn(),
  updateBotMemory: vi.fn(),
  undoBotMemory: vi.fn(),
  runBotMemoryTidy: vi.fn(),
  convergeBotMemories: vi.fn(),
}));

async function flush() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

describe("BotMemoryPanel", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.clearAllMocks();
    applyLocale("en");
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);

    vi.mocked(api.listBotMemories).mockResolvedValue({
      bot_id: "manager",
      mirror_dir: "~/looper-managers/manager",
      documents: [
        {
          bot_id: "manager",
          doc_key: "MEMORY.md",
          tier: "tier2_hot_memory",
          sha256: "abc12345",
          version: 2,
          chars: 28,
          line_count: 2,
          updated_at: "2026-12-23T00:00:00Z",
        },
      ],
    });
    vi.mocked(api.getBotMemory).mockResolvedValue({
      exists: true,
      document: {
        bot_id: "manager",
        doc_key: "MEMORY.md",
        tier: "tier2_hot_memory",
        content: "# Memory\n- Rule A [protected]\n",
        sha256: "abc12345",
        version: 2,
        chars: 28,
        line_count: 2,
        writers: {},
        tombstones: [],
        last_write_at: "2026-12-23T00:00:00Z",
        updated_at: "2026-12-23T00:00:00Z",
      },
      history: [
        {
          bot_id: "manager",
          doc_key: "MEMORY.md",
          version: 2,
          batch_id: "tidy-123456",
          prev_sha256: "prev0001",
          new_sha256: "abc12345",
          actor: "tidy_up",
          source_session: null,
          reason: "tidy-up (1 actions, -1 lines)",
          guardrail_events: [],
          undone_at: null,
          created_at: "2026-12-23T00:00:00Z",
        },
      ],
    });
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    host.remove();
  });

  it("loads MEMORY.md, saves with expected_version, and supports 1-click batch undo", async () => {
    vi.mocked(api.updateBotMemory).mockResolvedValue({
      document: {
        bot_id: "manager",
        doc_key: "MEMORY.md",
        tier: "tier2_hot_memory",
        content: "# Memory\n- Rule A [protected]\n- New note\n",
        sha256: "def67890",
        version: 3,
        chars: 39,
        line_count: 3,
        writers: {},
        tombstones: [],
        last_write_at: "2026-12-23T01:00:00Z",
        updated_at: "2026-12-23T01:00:00Z",
      },
      guardrail_events: [],
    });
    vi.mocked(api.undoBotMemory).mockResolvedValue({
      restored_documents: [],
      undone_batch_id: "tidy-123456",
    });

    await act(async () => {
      root.render(<BotMemoryPanel managerId="manager" managerName="Secretary" />);
    });
    await flush();

    const editor = host.querySelector("textarea") as HTMLTextAreaElement;
    expect(editor).toBeTruthy();
    expect(editor.value).toContain("Rule A [protected]");

    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
    await act(async () => {
      setter.call(editor, "# Memory\n- Rule A [protected]\n- New note\n");
      editor.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const saveBtn = host.querySelector("[data-bot-memory-save]") as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(false);
    await act(async () => {
      saveBtn.click();
    });
    await flush();

    expect(api.updateBotMemory).toHaveBeenCalledWith(
      expect.objectContaining({
        bot_id: "manager",
        doc_key: "MEMORY.md",
        expected_version: 2,
      }),
    );

    const historyToggle = host.querySelector("[data-bot-memory-history-toggle]") as HTMLButtonElement;
    await act(async () => {
      historyToggle.click();
    });
    await flush();

    const undoBtn = host.querySelector("[data-bot-memory-undo='tidy-123456']") as HTMLButtonElement;
    expect(undoBtn).toBeTruthy();
    await act(async () => {
      undoBtn.click();
    });
    await flush();

    expect(api.undoBotMemory).toHaveBeenCalledWith(
      expect.objectContaining({
        bot_id: "manager",
        batch_id: "tidy-123456",
      }),
    );
  });

  it("previews Tidy-up dry run without mutating memory", async () => {
    vi.mocked(api.runBotMemoryTidy).mockResolvedValue({
      bot_id: "manager",
      dry_run: true,
      applied: false,
      batch_id: null,
      actions: [{ op: "retire", lines: ["L2#a1b2"] }],
      skipped_actions: [],
      removed_lines: 1,
      total_lines_before: 12,
      reason: "dry_run",
    });

    await act(async () => {
      root.render(<BotMemoryPanel managerId="manager" managerName="Secretary" />);
    });
    await flush();

    const previewBtn = host.querySelector("[data-bot-memory-tidy-preview]") as HTMLButtonElement;
    await act(async () => {
      previewBtn.click();
    });
    await flush();

    expect(api.runBotMemoryTidy).toHaveBeenCalledWith({
      bot_id: "manager",
      dry_run: true,
      force: true,
    });
    expect(host.textContent).toContain("L2#a1b2");
  });
});
