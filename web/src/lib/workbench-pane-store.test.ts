// @vitest-environment happy-dom
import { beforeEach, describe, expect, it } from "vitest";
import {
  createDefaultWorkbenchPaneState,
  focusWorkbenchPane,
  loadWorkbenchPaneState,
  saveWorkbenchPaneState,
  setWorkbenchLayout,
  toggleWorkbenchPane,
} from "@/lib/workbench-pane-store";

describe("workbench-pane-store", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("lazy-mounts panes and keeps visited panes mounted across layout/tab switches", () => {
    let state = createDefaultWorkbenchPaneState();
    expect(state.layout).toBe("single");
    expect(state.visiblePanes).toEqual(["chat"]);
    expect(state.mountedPanes).toEqual(["chat"]);

    // Toggle diff ON -> promotes to split-2 and mounts diff
    state = toggleWorkbenchPane(state, "diff");
    expect(state.layout).toBe("split-2");
    expect(state.visiblePanes).toEqual(["chat", "diff"]);
    expect(state.mountedPanes).toEqual(["chat", "diff"]);

    // Switch to grid-4 -> mounts all 4 panes
    state = setWorkbenchLayout(state, "grid-4");
    expect(state.visiblePanes).toEqual(["chat", "diff", "terminal", "browser"]);
    expect(state.mountedPanes).toEqual(["chat", "diff", "terminal", "browser"]);

    // Switch back to single focused on diff -> hides others but keeps all 4 mounted (keep-alive)
    state = focusWorkbenchPane(state, "diff");
    state = setWorkbenchLayout(state, "single");
    expect(state.visiblePanes).toEqual(["diff"]);
    expect(state.focusedPane).toBe("diff");
    expect(state.mountedPanes).toEqual(["chat", "diff", "terminal", "browser"]);
  });

  it("persists visible layout per worktreeKey in localStorage", () => {
    const state = setWorkbenchLayout(createDefaultWorkbenchPaneState(), "split-2");
    saveWorkbenchPaneState("wt_alpha", state);

    const loaded = loadWorkbenchPaneState("wt_alpha");
    expect(loaded.layout).toBe("split-2");
    expect(loaded.visiblePanes).toEqual(["chat", "diff"]);
    expect(loadWorkbenchPaneState("wt_other").layout).toBe("single");
  });
});
