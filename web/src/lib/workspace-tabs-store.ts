import { useCallback, useEffect, useState } from "react";

export const WORKSPACE_TABS_STORAGE_KEY = "looper.ide.workspaces.v1";
export const MAX_OPEN_TABS = 12;
export const MAX_VISIBLE_PANES = 4;

export type WorkspaceLayoutMode = "single" | "split-2" | "grid-4";
export type WorkspaceTabRuntimeState = "working" | "needs_you" | "idle" | "archived";

export interface WorkspaceTabItem {
  id: string;
  sub: string;
  title: string;
  botId?: string | null;
  botName?: string | null;
  projectId?: string | null;
  workDir?: string | null;
  pinned?: boolean;
  unread?: boolean;
  runtimeState?: WorkspaceTabRuntimeState;
  lastVisitedAt: number;
}

export interface WorkspaceTabsState {
  version: 1;
  layout: WorkspaceLayoutMode;
  tabs: WorkspaceTabItem[];
  paneIds: string[];
  focusedPaneIndex: number;
}

export function visiblePaneCapacity(layout: WorkspaceLayoutMode): number {
  if (layout === "grid-4") return 4;
  if (layout === "split-2") return 2;
  return 1;
}

export function createEmptyWorkspaceTabsState(): WorkspaceTabsState {
  return {
    version: 1,
    layout: "single",
    tabs: [],
    paneIds: [],
    focusedPaneIndex: 0,
  };
}

function normalizeLayout(raw: unknown): WorkspaceLayoutMode {
  return raw === "split-2" || raw === "grid-4" ? raw : "single";
}

function normalizeRuntimeState(raw: unknown): WorkspaceTabRuntimeState {
  return raw === "working" || raw === "needs_you" || raw === "archived" ? raw : "idle";
}

function normalizeTab(raw: unknown): WorkspaceTabItem | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const id = typeof obj.id === "string" ? obj.id.trim() : "";
  const sub = typeof obj.sub === "string" ? obj.sub.trim() : id;
  if (!id || !sub) return null;
  const title = typeof obj.title === "string" && obj.title.trim() ? obj.title.trim() : id;
  return {
    id,
    sub,
    title,
    botId: typeof obj.botId === "string" ? obj.botId : null,
    botName: typeof obj.botName === "string" ? obj.botName : null,
    projectId: typeof obj.projectId === "string" ? obj.projectId : null,
    workDir: typeof obj.workDir === "string" ? obj.workDir : null,
    pinned: Boolean(obj.pinned),
    unread: Boolean(obj.unread),
    runtimeState: normalizeRuntimeState(obj.runtimeState),
    lastVisitedAt: typeof obj.lastVisitedAt === "number" && Number.isFinite(obj.lastVisitedAt)
      ? obj.lastVisitedAt
      : Date.now(),
  };
}

function sanitizeState(raw: WorkspaceTabsState): WorkspaceTabsState {
  const layout = normalizeLayout(raw.layout);
  const deduped: WorkspaceTabItem[] = [];
  const seen = new Set<string>();
  for (const tab of raw.tabs) {
    if (!tab.id || seen.has(tab.id)) continue;
    seen.add(tab.id);
    deduped.push(tab);
    if (deduped.length >= MAX_OPEN_TABS) break;
  }
  const tabSet = new Set(deduped.map((t) => t.id));
  const capacity = visiblePaneCapacity(layout);
  const paneIds: string[] = [];
  const seenPanes = new Set<string>();
  for (const pid of raw.paneIds) {
    if (!tabSet.has(pid) || seenPanes.has(pid)) continue;
    seenPanes.add(pid);
    paneIds.push(pid);
    if (paneIds.length >= capacity) break;
  }
  if (paneIds.length === 0 && deduped.length > 0) {
    paneIds.push(deduped[0].id);
  }
  const focusedPaneIndex =
    paneIds.length === 0
      ? 0
      : Math.max(0, Math.min(raw.focusedPaneIndex, paneIds.length - 1));
  return {
    version: 1,
    layout,
    tabs: deduped,
    paneIds,
    focusedPaneIndex,
  };
}

export function loadWorkspaceTabsState(): WorkspaceTabsState {
  try {
    const raw = window.localStorage.getItem(WORKSPACE_TABS_STORAGE_KEY);
    if (!raw) return createEmptyWorkspaceTabsState();
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (!parsed || typeof parsed !== "object") return createEmptyWorkspaceTabsState();
    const tabs = Array.isArray(parsed.tabs)
      ? parsed.tabs.map(normalizeTab).filter((t): t is WorkspaceTabItem => t !== null)
      : [];
    const paneIds = Array.isArray(parsed.paneIds)
      ? parsed.paneIds.filter((id): id is string => typeof id === "string" && id.trim().length > 0)
      : [];
    return sanitizeState({
      version: 1,
      layout: normalizeLayout(parsed.layout),
      tabs,
      paneIds,
      focusedPaneIndex: typeof parsed.focusedPaneIndex === "number" ? parsed.focusedPaneIndex : 0,
    });
  } catch {
    return createEmptyWorkspaceTabsState();
  }
}

export function saveWorkspaceTabsState(state: WorkspaceTabsState): void {
  try {
    window.localStorage.setItem(WORKSPACE_TABS_STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Ignore storage quota or restricted context errors.
  }
}

export function openWorkspaceTab(
  state: WorkspaceTabsState,
  input: Omit<WorkspaceTabItem, "lastVisitedAt"> & { lastVisitedAt?: number },
  options: { openInSidePane?: boolean; targetPaneIndex?: number; focus?: boolean } = {},
): WorkspaceTabsState {
  const now = input.lastVisitedAt ?? Date.now();
  const focus = options.focus !== false;
  const openInSidePane = Boolean(options.openInSidePane);

  let layout = state.layout;
  if (openInSidePane && layout === "single") {
    layout = "split-2";
  }
  const capacity = visiblePaneCapacity(layout);

  const existingIdx = state.tabs.findIndex((t) => t.id === input.id);
  let nextTabs: WorkspaceTabItem[];
  if (existingIdx >= 0) {
    const prev = state.tabs[existingIdx];
    const merged: WorkspaceTabItem = {
      ...prev,
      sub: input.sub || prev.sub,
      title: input.title || prev.title,
      botId: input.botId !== undefined ? input.botId : prev.botId,
      botName: input.botName !== undefined ? input.botName : prev.botName,
      projectId: input.projectId !== undefined ? input.projectId : prev.projectId,
      workDir: input.workDir !== undefined ? input.workDir : prev.workDir,
      pinned: input.pinned !== undefined ? input.pinned : prev.pinned,
      runtimeState: input.runtimeState ?? prev.runtimeState ?? "idle",
      unread: focus ? false : (input.unread ?? prev.unread ?? false),
      lastVisitedAt: now,
    };
    nextTabs = state.tabs.map((t, i) => (i === existingIdx ? merged : t));
  } else {
    nextTabs = [
      ...state.tabs,
      {
        ...input,
        unread: focus ? false : Boolean(input.unread),
        runtimeState: input.runtimeState ?? "idle",
        lastVisitedAt: now,
      },
    ];
    if (nextTabs.length > MAX_OPEN_TABS) {
      const visibleSet = new Set(state.paneIds);
      let evictIdx = -1;
      let oldest = Number.POSITIVE_INFINITY;
      for (let i = 0; i < nextTabs.length - 1; i++) {
        const candidate = nextTabs[i];
        if (candidate.pinned || visibleSet.has(candidate.id)) continue;
        if (candidate.lastVisitedAt < oldest) {
          oldest = candidate.lastVisitedAt;
          evictIdx = i;
        }
      }
      if (evictIdx === -1) {
        for (let i = 0; i < nextTabs.length - 1; i++) {
          const candidate = nextTabs[i];
          if (candidate.pinned) continue;
          if (candidate.lastVisitedAt < oldest) {
            oldest = candidate.lastVisitedAt;
            evictIdx = i;
          }
        }
      }
      if (evictIdx >= 0) {
        nextTabs = nextTabs.filter((_, idx) => idx !== evictIdx);
      } else {
        nextTabs = nextTabs.slice(nextTabs.length - MAX_OPEN_TABS);
      }
    }
  }

  const nextPanes = [...state.paneIds].slice(0, capacity);
  const alreadyInPaneIdx = nextPanes.indexOf(input.id);
  let focusedPaneIndex = state.focusedPaneIndex;

  if (alreadyInPaneIdx >= 0) {
    if (focus) focusedPaneIndex = alreadyInPaneIdx;
  } else if (openInSidePane) {
    if (nextPanes.length < capacity) {
      nextPanes.push(input.id);
      if (focus) focusedPaneIndex = nextPanes.length - 1;
    } else {
      const sideIdx = Math.min(capacity - 1, Math.max(1, nextPanes.length - 1));
      nextPanes[sideIdx] = input.id;
      if (focus) focusedPaneIndex = sideIdx;
    }
  } else {
    const slot =
      typeof options.targetPaneIndex === "number"
        ? Math.max(0, Math.min(options.targetPaneIndex, capacity - 1))
        : Math.max(0, Math.min(state.focusedPaneIndex, capacity - 1));
    if (nextPanes.length === 0) {
      nextPanes.push(input.id);
      focusedPaneIndex = 0;
    } else if (slot < nextPanes.length) {
      nextPanes[slot] = input.id;
      if (focus) focusedPaneIndex = slot;
    } else {
      nextPanes.push(input.id);
      if (focus) focusedPaneIndex = nextPanes.length - 1;
    }
  }

  return sanitizeState({
    version: 1,
    layout,
    tabs: nextTabs,
    paneIds: nextPanes,
    focusedPaneIndex,
  });
}

export function closeWorkspaceTab(state: WorkspaceTabsState, tabId: string): WorkspaceTabsState {
  const remainingTabs = state.tabs.filter((t) => t.id !== tabId);
  if (remainingTabs.length === state.tabs.length) return state;

  const paneIdx = state.paneIds.indexOf(tabId);
  const nextPanes = [...state.paneIds];
  if (paneIdx >= 0) {
    const inUse = new Set(nextPanes);
    const replacement = [...remainingTabs]
      .filter((t) => !inUse.has(t.id))
      .sort((a, b) => b.lastVisitedAt - a.lastVisitedAt)[0];
    if (replacement) {
      nextPanes[paneIdx] = replacement.id;
    } else {
      nextPanes.splice(paneIdx, 1);
    }
  }

  const nextFocused =
    nextPanes.length === 0
      ? 0
      : Math.max(0, Math.min(state.focusedPaneIndex, nextPanes.length - 1));

  return sanitizeState({
    version: 1,
    layout: state.layout,
    tabs: remainingTabs,
    paneIds: nextPanes,
    focusedPaneIndex: nextFocused,
  });
}

export function setWorkspaceLayout(
  state: WorkspaceTabsState,
  layout: WorkspaceLayoutMode,
): WorkspaceTabsState {
  const capacity = visiblePaneCapacity(layout);
  let nextPanes: string[];
  if (capacity <= state.paneIds.length) {
    const focusedId = state.paneIds[state.focusedPaneIndex] ?? state.paneIds[0];
    nextPanes = focusedId ? [focusedId] : [];
    for (const pid of state.paneIds) {
      if (nextPanes.length >= capacity) break;
      if (!nextPanes.includes(pid)) nextPanes.push(pid);
    }
  } else {
    nextPanes = [...state.paneIds];
    const inUse = new Set(nextPanes);
    const candidates = [...state.tabs]
      .filter((t) => !inUse.has(t.id))
      .sort((a, b) => b.lastVisitedAt - a.lastVisitedAt);
    for (const candidate of candidates) {
      if (nextPanes.length >= capacity) break;
      nextPanes.push(candidate.id);
    }
  }

  const focusedId = state.paneIds[state.focusedPaneIndex];
  const nextFocused = focusedId && nextPanes.includes(focusedId)
    ? nextPanes.indexOf(focusedId)
    : 0;

  return sanitizeState({
    version: 1,
    layout,
    tabs: state.tabs,
    paneIds: nextPanes,
    focusedPaneIndex: nextFocused,
  });
}

export function focusWorkspacePane(state: WorkspaceTabsState, paneIndex: number): WorkspaceTabsState {
  if (state.paneIds.length === 0) return state;
  const clamped = Math.max(0, Math.min(paneIndex, state.paneIds.length - 1));
  const activeId = state.paneIds[clamped];
  const nextTabs = state.tabs.map((t) =>
    t.id === activeId ? { ...t, unread: false, lastVisitedAt: Date.now() } : t,
  );
  return sanitizeState({
    ...state,
    tabs: nextTabs,
    focusedPaneIndex: clamped,
  });
}

export function updateWorkspaceTabMeta(
  state: WorkspaceTabsState,
  id: string,
  patch: Partial<Omit<WorkspaceTabItem, "id">>,
): WorkspaceTabsState {
  let changed = false;
  const nextTabs = state.tabs.map((t) => {
    if (t.id !== id) return t;
    const next: WorkspaceTabItem = {
      ...t,
      ...patch,
    };
    if (
      next.title !== t.title
      || next.sub !== t.sub
      || next.runtimeState !== t.runtimeState
      || next.unread !== t.unread
      || next.workDir !== t.workDir
      || next.projectId !== t.projectId
      || next.botId !== t.botId
      || next.botName !== t.botName
    ) {
      changed = true;
      return next;
    }
    return t;
  });
  return changed ? { ...state, tabs: nextTabs } : state;
}

export function syncFleetStatesToTabs(
  state: WorkspaceTabsState,
  runtimeByTabId: ReadonlyMap<string, WorkspaceTabRuntimeState>,
): WorkspaceTabsState {
  if (runtimeByTabId.size === 0 || state.tabs.length === 0) return state;
  const focusedId = state.paneIds[state.focusedPaneIndex] ?? null;
  let changed = false;
  const nextTabs = state.tabs.map((tab) => {
    const nextRuntime = runtimeByTabId.get(tab.id);
    if (!nextRuntime || nextRuntime === tab.runtimeState) return tab;
    changed = true;
    const becameNeedsYou = nextRuntime === "needs_you" && tab.id !== focusedId;
    return {
      ...tab,
      runtimeState: nextRuntime,
      unread: becameNeedsYou ? true : tab.unread,
    };
  });
  return changed ? { ...state, tabs: nextTabs } : state;
}

export function formatElapsedCompact(startedAtIso: string | null | undefined, nowMs = Date.now()): string {
  if (!startedAtIso) return "";
  const parsed = Date.parse(startedAtIso);
  if (!Number.isFinite(parsed)) return "";
  const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000));
  if (diffSec < 60) return `${diffSec}s`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  return `${hours}h`;
}

export function useWorkspaceTabsStore() {
  const [state, setState] = useState<WorkspaceTabsState>(() => loadWorkspaceTabsState());

  useEffect(() => {
    saveWorkspaceTabsState(state);
  }, [state]);

  const openTab = useCallback(
    (
      tab: Omit<WorkspaceTabItem, "lastVisitedAt"> & { lastVisitedAt?: number },
      options?: { openInSidePane?: boolean; targetPaneIndex?: number; focus?: boolean },
    ) => {
      setState((prev) => openWorkspaceTab(prev, tab, options));
    },
    [],
  );

  const closeTab = useCallback((tabId: string) => {
    setState((prev) => closeWorkspaceTab(prev, tabId));
  }, []);

  const setLayout = useCallback((layout: WorkspaceLayoutMode) => {
    setState((prev) => setWorkspaceLayout(prev, layout));
  }, []);

  const focusPane = useCallback((paneIndex: number) => {
    setState((prev) => focusWorkspacePane(prev, paneIndex));
  }, []);

  const updateMeta = useCallback(
    (id: string, patch: Partial<Omit<WorkspaceTabItem, "id">>) => {
      setState((prev) => updateWorkspaceTabMeta(prev, id, patch));
    },
    [],
  );

  const syncFleet = useCallback(
    (runtimeByTabId: ReadonlyMap<string, WorkspaceTabRuntimeState>) => {
      setState((prev) => syncFleetStatesToTabs(prev, runtimeByTabId));
    },
    [],
  );

  const focusedTabId = state.paneIds[state.focusedPaneIndex] ?? state.tabs[0]?.id ?? null;
  const visibleTabs = state.paneIds
    .map((id) => state.tabs.find((t) => t.id === id))
    .filter((t): t is WorkspaceTabItem => Boolean(t));

  return {
    state,
    tabs: state.tabs,
    layout: state.layout,
    paneIds: state.paneIds,
    focusedPaneIndex: state.focusedPaneIndex,
    focusedTabId,
    visibleTabs,
    openTab,
    closeTab,
    setLayout,
    focusPane,
    updateMeta,
    syncFleet,
  };
}
