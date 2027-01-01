// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearCommandPaletteCache,
  clearWorkbenchPaletteContext,
  CommandPalette,
  setWorkbenchPaletteContext,
  warmCommandPaletteCache,
  WORKBENCH_OPEN_DIFF_FILE_EVENT,
} from "@/components/command-palette";
import { WORKBENCH_FOCUS_PANE_EVENT } from "@/components/workbench-four-pane-shell";
import {
  createEmptyWorkspaceTabsState,
  openWorkspaceTab,
  saveWorkspaceTabsState,
} from "@/lib/workspace-tabs-store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("CommandPalette workbench integration", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    clearCommandPaletteCache();
    clearWorkbenchPaletteContext();
    warmCommandPaletteCache({
      managers: [{ id: "manager", name: "Secretary", enabled: true }],
      sessions: [],
      poolAccounts: [],
      playbooks: [],
      fetchedAt: Date.now(),
    });
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    clearWorkbenchPaletteContext();
    vi.restoreAllMocks();
  });

  it("fuzzy searches Worktrees, Changed Files, and Workbench pane actions", async () => {
    const wtState = openWorkspaceTab(createEmptyWorkspaceTabsState(), {
      id: "task:t_wt1",
      sub: "task/t_wt1",
      title: "Feature Workbench",
      workDir: "/repo/wt-feature",
      runtimeState: "working",
    });
    saveWorkspaceTabsState(wtState);
    setWorkbenchPaletteContext({
      worktreeKey: "wt_1",
      branch: "codex/v220-track-b-web",
      changedFiles: ["web/src/components/workbench-four-pane-shell.tsx"],
    });

    const onClose = vi.fn();
    const onNavigateWork = vi.fn();
    const focusEvents: Array<Record<string, unknown>> = [];
    const fileEvents: Array<Record<string, unknown>> = [];
    const onFocus = (ev: Event) => focusEvents.push((ev as CustomEvent).detail);
    const onFile = (ev: Event) => fileEvents.push((ev as CustomEvent).detail);
    window.addEventListener(WORKBENCH_FOCUS_PANE_EVENT, onFocus);
    window.addEventListener(WORKBENCH_OPEN_DIFF_FILE_EVENT, onFile);

    await act(async () => {
      root.render(
        <CommandPalette
          open
          onClose={onClose}
          onNavigatePage={() => {}}
          onNavigateWork={onNavigateWork}
          onOpenSettings={() => {}}
        />,
      );
    });

    // Worktree and Changed File groups are visible
    expect(host.querySelector("[data-palette-group='worktrees']")).not.toBeNull();
    expect(host.querySelector("[data-palette-group='files']")).not.toBeNull();

    // Fuzzy search for the changed file
    const input = host.querySelector<HTMLInputElement>("input[type='text']")!;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(input, "four-pane");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const options = Array.from(host.querySelectorAll<HTMLButtonElement>("[role='option']"));
    const fileOpt = options.find((o) => o.textContent?.includes("workbench-four-pane-shell.tsx"));
    expect(fileOpt).toBeDefined();
    act(() => fileOpt!.click());

    expect(fileEvents).toEqual([{ filePath: "web/src/components/workbench-four-pane-shell.tsx" }]);
    expect(onClose).toHaveBeenCalledTimes(1);

    window.removeEventListener(WORKBENCH_FOCUS_PANE_EVENT, onFocus);
    window.removeEventListener(WORKBENCH_OPEN_DIFF_FILE_EVENT, onFile);
  });
});
