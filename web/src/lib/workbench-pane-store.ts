import { useCallback, useEffect, useState } from "react";

export type WorkbenchPaneId = "chat" | "diff" | "terminal" | "browser";
export type WorkbenchLayoutMode = "single" | "split-2" | "grid-4";

export const WORKBENCH_PANE_IDS: readonly WorkbenchPaneId[] = [
  "chat",
  "diff",
  "terminal",
  "browser",
] as const;

export const WORKBENCH_PANE_STORAGE_PREFIX = "looper.workbench.panes.v1:";

export interface WorkbenchPaneState {
  layout: WorkbenchLayoutMode;
  visiblePanes: WorkbenchPaneId[];
  focusedPane: WorkbenchPaneId;
  /** Panes that have been visited at least once in this worktree and stay mounted (keep-alive). */
  mountedPanes: WorkbenchPaneId[];
}

function isPaneId(raw: unknown): raw is WorkbenchPaneId {
  return raw === "chat" || raw === "diff" || raw === "terminal" || raw === "browser";
}

function isLayoutMode(raw: unknown): raw is WorkbenchLayoutMode {
  return raw === "single" || raw === "split-2" || raw === "grid-4";
}

export function workbenchLayoutCapacity(layout: WorkbenchLayoutMode): number {
  if (layout === "grid-4") return 4;
  if (layout === "split-2") return 2;
  return 1;
}

export function createDefaultWorkbenchPaneState(): WorkbenchPaneState {
  return {
    layout: "single",
    visiblePanes: ["chat"],
    focusedPane: "chat",
    mountedPanes: ["chat"],
  };
}

function dedupePanes(panes: readonly WorkbenchPaneId[]): WorkbenchPaneId[] {
  const out: WorkbenchPaneId[] = [];
  const seen = new Set<WorkbenchPaneId>();
  for (const pane of panes) {
    if (!seen.has(pane)) {
      seen.add(pane);
      out.push(pane);
    }
  }
  return out;
}

function sanitizePaneState(raw: WorkbenchPaneState): WorkbenchPaneState {
  const layout: WorkbenchLayoutMode = isLayoutMode(raw.layout) ? raw.layout : "single";
  const cap = workbenchLayoutCapacity(layout);
  let visible = dedupePanes(raw.visiblePanes.filter(isPaneId)).slice(0, cap);
  if (visible.length === 0) {
    visible = ["chat"];
  }
  const focusedPane = visible.includes(raw.focusedPane) ? raw.focusedPane : visible[0];
  const mountedPanes = dedupePanes([
    ...raw.mountedPanes.filter(isPaneId),
    ...visible,
    focusedPane,
  ]);
  return {
    layout,
    visiblePanes: visible,
    focusedPane,
    mountedPanes,
  };
}

export function loadWorkbenchPaneState(worktreeKey: string): WorkbenchPaneState {
  const key = worktreeKey.trim();
  if (!key || typeof window === "undefined") {
    return createDefaultWorkbenchPaneState();
  }
  try {
    const raw = window.localStorage.getItem(`${WORKBENCH_PANE_STORAGE_PREFIX}${key}`);
    if (!raw) return createDefaultWorkbenchPaneState();
    const parsed = JSON.parse(raw) as Partial<WorkbenchPaneState>;
    if (!parsed || typeof parsed !== "object") return createDefaultWorkbenchPaneState();
    const visiblePanes = Array.isArray(parsed.visiblePanes)
      ? parsed.visiblePanes.filter(isPaneId)
      : ["chat" as WorkbenchPaneId];
    const focusedPane = isPaneId(parsed.focusedPane) ? parsed.focusedPane : (visiblePanes[0] ?? "chat");
    // Only visible panes mount initially on fresh page load (lazy mount); keep-alive grows as user visits panes.
    return sanitizePaneState({
      layout: isLayoutMode(parsed.layout) ? parsed.layout : "single",
      visiblePanes,
      focusedPane,
      mountedPanes: visiblePanes,
    });
  } catch {
    return createDefaultWorkbenchPaneState();
  }
}

export function saveWorkbenchPaneState(worktreeKey: string, state: WorkbenchPaneState): void {
  const key = worktreeKey.trim();
  if (!key || typeof window === "undefined") return;
  try {
    window.localStorage.setItem(
      `${WORKBENCH_PANE_STORAGE_PREFIX}${key}`,
      JSON.stringify({
        layout: state.layout,
        visiblePanes: state.visiblePanes,
        focusedPane: state.focusedPane,
      }),
    );
  } catch {
    // Ignore storage errors.
  }
}

export function focusWorkbenchPane(
  state: WorkbenchPaneState,
  pane: WorkbenchPaneId,
): WorkbenchPaneState {
  const cap = workbenchLayoutCapacity(state.layout);
  let visible = [...state.visiblePanes];
  if (!visible.includes(pane)) {
    if (visible.length < cap) {
      visible.push(pane);
    } else if (cap === 1) {
      visible = [pane];
    } else {
      // Replace the last non-focused slot (keep primary pane when in split-2)
      const replaceIdx = visible.length - 1;
      visible[replaceIdx] = pane;
    }
  }
  return sanitizePaneState({
    ...state,
    visiblePanes: visible,
    focusedPane: pane,
    mountedPanes: [...state.mountedPanes, pane],
  });
}

export function toggleWorkbenchPane(
  state: WorkbenchPaneState,
  pane: WorkbenchPaneId,
): WorkbenchPaneState {
  const isVisible = state.visiblePanes.includes(pane);
  if (isVisible) {
    if (state.visiblePanes.length <= 1) {
      // Always keep at least one pane visible; fall back to chat if closing non-chat.
      if (pane !== "chat") {
        return focusWorkbenchPane(state, "chat");
      }
      return state;
    }
    const remaining = state.visiblePanes.filter((p) => p !== pane);
    const nextLayout: WorkbenchLayoutMode =
      remaining.length === 1 ? "single" : remaining.length <= 2 ? "split-2" : state.layout;
    return sanitizePaneState({
      ...state,
      layout: nextLayout,
      visiblePanes: remaining,
      focusedPane: state.focusedPane === pane ? remaining[0] : state.focusedPane,
    });
  }

  // Turning ON a hidden pane: promote single -> split-2 or split-2 -> grid-4 if needed.
  let nextLayout = state.layout;
  if (state.visiblePanes.length >= workbenchLayoutCapacity(nextLayout)) {
    nextLayout = nextLayout === "single" ? "split-2" : "grid-4";
  }
  return sanitizePaneState({
    ...state,
    layout: nextLayout,
    visiblePanes: [...state.visiblePanes, pane],
    focusedPane: pane,
    mountedPanes: [...state.mountedPanes, pane],
  });
}

export function setWorkbenchLayout(
  state: WorkbenchPaneState,
  layout: WorkbenchLayoutMode,
): WorkbenchPaneState {
  const cap = workbenchLayoutCapacity(layout);
  let visible: WorkbenchPaneId[];
  if (cap <= state.visiblePanes.length) {
    visible = [state.focusedPane, ...state.visiblePanes.filter((p) => p !== state.focusedPane)].slice(0, cap);
  } else {
    visible = [...state.visiblePanes];
    for (const candidate of WORKBENCH_PANE_IDS) {
      if (visible.length >= cap) break;
      if (!visible.includes(candidate)) visible.push(candidate);
    }
  }
  return sanitizePaneState({
    layout,
    visiblePanes: visible,
    focusedPane: visible.includes(state.focusedPane) ? state.focusedPane : visible[0],
    mountedPanes: [...state.mountedPanes, ...visible],
  });
}

export function useWorkbenchPaneStore(worktreeKey: string, initialPane?: WorkbenchPaneId) {
  const [state, setState] = useState<WorkbenchPaneState>(() => {
    const loaded = loadWorkbenchPaneState(worktreeKey);
    return initialPane && initialPane !== "chat" ? focusWorkbenchPane(loaded, initialPane) : loaded;
  });

  useEffect(() => {
    const loaded = loadWorkbenchPaneState(worktreeKey);
    setState(initialPane && initialPane !== "chat" ? focusWorkbenchPane(loaded, initialPane) : loaded);
  }, [worktreeKey, initialPane]);

  useEffect(() => {
    saveWorkbenchPaneState(worktreeKey, state);
  }, [worktreeKey, state]);

  const focusPane = useCallback((pane: WorkbenchPaneId) => {
    setState((prev) => focusWorkbenchPane(prev, pane));
  }, []);

  const togglePane = useCallback((pane: WorkbenchPaneId) => {
    setState((prev) => toggleWorkbenchPane(prev, pane));
  }, []);

  const setLayout = useCallback((layout: WorkbenchLayoutMode) => {
    setState((prev) => setWorkbenchLayout(prev, layout));
  }, []);

  return {
    state,
    layout: state.layout,
    visiblePanes: state.visiblePanes,
    focusedPane: state.focusedPane,
    mountedPanes: state.mountedPanes,
    focusPane,
    togglePane,
    setLayout,
  };
}
