import { createContext, createElement, useCallback, useContext, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import type { ActivityEvent, TaskDetail } from "@/lib/api";
import type { WorkIdentity, WorkPaneMessage } from "@/components/work-conversation";

type Anchor = { key: string; offset: number };
type Watermark = { key: string; seq: number; time: number | null };
type View = { anchor: Anchor | null; top: number; bottom: boolean };
interface ConversationState {
  version: 1;
  draft: string;
  staged: string[];
  history: string[];
  view: View;
  left: Watermark | null;
}
interface CachedConversation {
  messages: WorkPaneMessage[];
  messagesLoaded: boolean;
  activity: ActivityEvent[];
  hasMore: boolean;
  task?: TaskDetail;
}
const MAX_CACHED_CONVERSATIONS = 20;
const MAX_ROW_SIZES_PER_THREAD = 1000;
const STICK_BOTTOM_THRESHOLD_PX = 4;

const initial = (): ConversationState => ({ version: 1, draft: "", staged: [], history: [],
  view: { anchor: null, top: 0, bottom: true }, left: null });
export function workConversationKey(identity: WorkIdentity): string {
  const owner = identity.kind === "manager" ? identity.managerId ?? "manager" : identity.taskId;
  const sid = identity.sessionId ?? (identity.kind === "planner" ? `planner-${owner}` : identity.kind === "task" ? `task-chat:${owner}` : "");
  return `looper.work.conversation.v1.${encodeURIComponent(JSON.stringify([identity.kind, owner, sid]))}`;
}
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === "string");
const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
function valid(value: ConversationState): boolean {
  return !!value && value.version === 1 && typeof value.draft === "string" && strings(value.staged) && strings(value.history)
    && !!value.view && finite(value.view.top) && typeof value.view.bottom === "boolean"
    && (value.view.anchor === null || (!!value.view.anchor && typeof value.view.anchor.key === "string" && finite(value.view.anchor.offset)))
    && (value.left === null || (!!value.left && typeof value.left.key === "string" && finite(value.left.seq)
      && (value.left.time === null || finite(value.left.time))));
}

/** View/composer state survives cache eviction. Sensitive conversation rows never enter storage. */
export function createWorkConversationStore() {
  const states = new Map<string, ConversationState>();
  const caches = new Map<string, CachedConversation>();
  const rowSizesByKey = new Map<string, Map<string, number>>();
  const keyListeners = new Map<string, Set<() => void>>();
  const globalListeners = new Set<() => void>();
  const storageTimers = new Map<string, ReturnType<typeof setTimeout>>();
  let selected = "";

  const notifyKey = (key: string) => {
    const bucket = keyListeners.get(key);
    if (bucket) {
      for (const listener of [...bucket]) listener();
    }
    if (globalListeners.size > 0) {
      for (const listener of [...globalListeners]) listener();
    }
  };

  const subscribeKey = (key: string, callback: () => void) => {
    let bucket = keyListeners.get(key);
    if (!bucket) {
      bucket = new Set();
      keyListeners.set(key, bucket);
    }
    bucket.add(callback);
    return () => {
      bucket.delete(callback);
      if (bucket.size === 0) keyListeners.delete(key);
    };
  };

  const writeStorage = (key: string, value: ConversationState) => {
    // Input history comes from server messages again on reload, like the conversation itself.
    try { sessionStorage.setItem(key, JSON.stringify({ ...value, history: [] })); } catch { /* Memory stays writable. */ }
  };
  const cancelStorageTimer = (key: string) => {
    const timer = storageTimers.get(key);
    if (timer !== undefined) { clearTimeout(timer); storageTimers.delete(key); }
  };
  const flush = (key: string) => {
    if (!storageTimers.has(key)) return;
    cancelStorageTimer(key);
    const value = states.get(key);
    if (value) writeStorage(key, value);
  };
  const read = (key: string) => {
    if (!states.has(key)) {
      let value = initial();
      try {
        const saved = JSON.parse(sessionStorage.getItem(key) ?? "null") as ConversationState;
        if (valid(saved)) value = saved;
      } catch { /* Blocked storage, old and corrupt values fall back to memory. */ }
      states.set(key, value);
    }
    return states.get(key)!;
  };
  const patch = (key: string, update: Partial<ConversationState>) => {
    const value = { ...read(key), ...update };
    states.set(key, value);
    cancelStorageTimer(key);
    writeStorage(key, value);
    notifyKey(key);
  };
  const patchView = (key: string, view: View, options?: { deferStorage?: boolean }) => {
    // Update view in place without notifying listeners so scroll never triggers full React re-renders.
    const value = read(key);
    value.view = view;
    if (options?.deferStorage) {
      cancelStorageTimer(key);
      storageTimers.set(key, setTimeout(() => {
        storageTimers.delete(key);
        const latest = states.get(key);
        if (latest) writeStorage(key, latest);
      }, 200));
    } else {
      cancelStorageTimer(key);
      writeStorage(key, value);
    }
  };
  const cached = (key: string) => {
    const value = caches.get(key);
    if (value) { caches.delete(key); caches.set(key, value); }
    return value;
  };
  const evict = (key: string) => {
    caches.delete(key);
    rowSizesByKey.delete(key);
  };
  const rowSizes = (key: string): Map<string, number> => {
    let map = rowSizesByKey.get(key);
    if (map) {
      rowSizesByKey.delete(key);
      rowSizesByKey.set(key, map);
      return map;
    }
    map = new Map<string, number>();
    rowSizesByKey.set(key, map);
    while (rowSizesByKey.size > MAX_CACHED_CONVERSATIONS) {
      const oldest = [...rowSizesByKey.keys()].find(candidate => candidate !== selected && candidate !== key);
      if (!oldest) break;
      rowSizesByKey.delete(oldest);
    }
    return map;
  };
  const rememberRowSize = (key: string, rowKey: string, height: number) => {
    if (!Number.isFinite(height) || height <= 0) return;
    const map = rowSizes(key);
    map.set(rowKey, height);
    if (map.size > MAX_ROW_SIZES_PER_THREAD) {
      const first = map.keys().next();
      if (!first.done) map.delete(first.value);
    }
  };
  return {
    read, patch, patchView, flush, cached, evict, rowSizes, rememberRowSize, subscribeKey,
    subscribe: (callback: () => void) => {
      globalListeners.add(callback);
      return () => { globalListeners.delete(callback); };
    },
    select: (key: string) => { selected = key; },
    cache: (key: string, update: Partial<CachedConversation>) => {
      const value = { messages: [], messagesLoaded: false, activity: [], hasMore: false, ...caches.get(key), ...update };
      if (update.messages !== undefined) value.messagesLoaded = true;
      // Keep a contiguous window around an older reading anchor, otherwise the latest rows.
      const rows = [...value.messages.map(row => ({ key: `message:${row.id}`, time: row.created_at, row, source: "message" as const })),
        ...value.activity.map(row => ({ key: `activity:${row.seq}`, time: row.created_at, row, source: "activity" as const }))]
        .sort((a, b) => (Date.parse(a.time ?? "") || 0) - (Date.parse(b.time ?? "") || 0));
      const anchorIndex = rows.findIndex(row => row.key === read(key).view.anchor?.key);
      const start = anchorIndex >= 0 && anchorIndex < rows.length - 1000
        ? Math.max(0, anchorIndex - 500) : Math.max(0, rows.length - 1000);
      const window = rows.slice(start, start + 1000);
      if (start > 0 && value.activity.length) value.hasMore = true;
      value.messages = window.flatMap(item => item.source === "message" ? [{ ...item.row, streaming: false }] : []);
      value.activity = window.flatMap(item => item.source === "activity" ? [item.row] : []);
      caches.delete(key); caches.set(key, value);
      while (caches.size > MAX_CACHED_CONVERSATIONS) {
        const oldest = [...caches.keys()].find(candidate => candidate !== selected);
        if (!oldest) break;
        caches.delete(oldest);
      }
    },
    clear: () => {
      for (const timer of storageTimers.values()) clearTimeout(timer);
      storageTimers.clear();
      states.clear(); caches.clear(); rowSizesByKey.clear(); selected = "";
    },
  };
}
type Store = ReturnType<typeof createWorkConversationStore>;
// Standalone panes use this fallback; the Work page owns a fresh store for its lifetime.
const standalone = createWorkConversationStore();
const Context = createContext<Store>(standalone);
export const clearWorkConversationMemory = () => standalone.clear();
export function WorkConversationStateProvider({ children, store }: { children: ReactNode; store?: Store }) {
  const [owned] = useState(createWorkConversationStore);
  return createElement(Context.Provider, { value: store ?? owned }, children);
}
export const useWorkConversationStore = () => useContext(Context);

export function useWorkConversationState(identity: WorkIdentity) {
  const store = useWorkConversationStore();
  const key = workConversationKey(identity);
  const subscribeForKey = useCallback(
    (onStoreChange: () => void) => store.subscribeKey(key, onStoreChange),
    [store, key],
  );
  const getSnapshot = useCallback(() => store.read(key), [store, key]);
  const value = useSyncExternalStore(subscribeForKey, getSnapshot);
  return { key, store, value,
    setDraft: (draft: string) => store.patch(key, { draft }),
    setStaged: (staged: string[]) => store.patch(key, { staged: [...staged] }),
    rememberHistory: (history: string[]) => {
      const next = history.slice(-100);
      if (JSON.stringify(next) !== JSON.stringify(store.read(key).history)) store.patch(key, { history: next });
    },
  };
}

/**
 * Source-tracked scroll anchoring without MutationObserver or per-row ResizeObserver layout thrash.
 * Scrolling up 1 line immediately detaches stick-to-bottom so streaming never hijacks user scroll.
 */
export function useWorkConversationViewport(identity: WorkIdentity, ready: boolean, contentSignature?: string) {
  const store = useWorkConversationStore();
  const key = workConversationKey(identity);
  const viewport = useRef<HTMLDivElement>(null);
  const [divider, setDivider] = useState<string | null>(null);
  const adjust = useRef<(() => void) | null>(null);
  const send = useRef<{ key: string; run: () => void } | null>(null);
  const isReady = useRef(ready);
  isReady.current = ready;

  useLayoutEffect(() => {
    const element = viewport.current;
    if (!element) return;
    store.select(key);
    const saved = store.read(key);
    const left = saved.left;
    let view = saved.view;
    let displayed: Watermark | null = null;
    let restored = false;
    let forceBottom = false;
    // Returning readers keep their departure position through cache revalidation,
    // even if that position used to be the bottom. User scrolling or sending resumes following.
    let followBottom = saved.view.anchor === null;
    let programmaticScroll = false;
    let positionedTop: number | null = null;
    let alive = true;

    const rows = () => [...element.querySelectorAll<HTMLElement>("[data-feed-key]")];
    const visible = () => element.clientHeight > 0;
    const position = (top: number) => {
      programmaticScroll = true;
      element.scrollTop = top;
      positionedTop = element.scrollTop;
      queueMicrotask(() => {
        programmaticScroll = false;
      });
    };

    const readDisplayed = (all: HTMLElement[]) => {
      const last = all.at(-1);
      if (!last) return;
      let seq = 0;
      for (const row of all) {
        const value = Number(row.dataset.activitySeq) || 0;
        if (value > seq) seq = value;
      }
      const time = Number(last.dataset.rowTime);
      displayed = { key: last.dataset.feedKey!, seq, time: Number.isFinite(time) && last.dataset.rowTime ? time : null };
    };

    const capture = (allRows?: HTMLElement[]) => {
      if (!alive || !visible() || !isReady.current || !restored) return;
      const top = element.getBoundingClientRect().top;
      const list = allRows ?? rows();
      const anchor = list.find(row => row.getBoundingClientRect().bottom > top);
      const gap = element.scrollHeight - element.scrollTop - element.clientHeight;
      view = {
        top: element.scrollTop,
        bottom: gap <= STICK_BOTTOM_THRESHOLD_PX,
        anchor: anchor ? { key: anchor.dataset.feedKey!, offset: anchor.getBoundingClientRect().top - top } : null,
      };
    };

    const updateDivider = (all: HTMLElement[]) => {
      if (left) {
        const index = all.findIndex(row => row.dataset.feedKey === left.key);
        const next = index >= 0 ? all[index + 1] : all.find(row =>
          Number(row.dataset.activitySeq) > left.seq || (left.time !== null && Number(row.dataset.rowTime) > left.time));
        setDivider(previous => previous === (next?.dataset.feedKey ?? null) ? previous : next?.dataset.feedKey ?? null);
      } else {
        setDivider(previous => previous === null ? previous : null);
      }
    };

    const update = () => {
      if (!alive || !visible() || !isReady.current) return;
      // Fast O(1) stick-to-bottom path for active streaming when already restored: avoids getBoundingClientRect loops.
      if (forceBottom || (restored && view.bottom && followBottom)) {
        position(element.scrollHeight);
        view = { top: element.scrollTop, bottom: true, anchor: null };
        forceBottom = false;
        const all = rows();
        readDisplayed(all);
        if (left) updateDivider(all);
        return;
      }

      const all = rows();
      // A task header can arrive before its history, and activity has its own read.
      // Do not replace a saved anchor with the geometry of that placeholder.
      if (!restored && view.anchor && !all.some(row => row.dataset.feedKey === view.anchor!.key)
        && element.querySelector("[data-work-rows-loading]")) return;

      const anchor = view.anchor ? all.find(row => row.dataset.feedKey === view.anchor!.key) : undefined;
      if (anchor && view.anchor) {
        const delta = anchor.getBoundingClientRect().top - element.getBoundingClientRect().top - view.anchor.offset;
        if (!restored || Math.abs(delta) > 0.5) {
          position(element.scrollTop + delta);
        }
      } else if (!restored) {
        position(view.anchor || !view.bottom ? view.top : element.scrollHeight);
      }

      restored = true;
      forceBottom = false;
      readDisplayed(all);
      updateDivider(all);
      if (followBottom && view.bottom) {
        view = { top: element.scrollTop, bottom: true, anchor: null };
      } else {
        capture(all);
      }
    };

    // Observe ONLY the single viewport container (never individual rows or subtree mutations).
    const resize = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    resize?.observe(element);

    const snapshot = () => {
      if (!visible() || !isReady.current || !restored) { store.flush(key); return; }
      capture();
      store.patch(key, { view, ...(displayed ? { left: displayed } : {}) });
    };
    const pagehide = () => snapshot();

    const scrolled = () => {
      if (!visible() || !isReady.current || !restored) return;
      if (programmaticScroll && positionedTop !== null && Math.abs(element.scrollTop - positionedTop) <= 1) {
        programmaticScroll = false;
        return;
      }
      programmaticScroll = false;
      positionedTop = null;
      const gap = element.scrollHeight - element.scrollTop - element.clientHeight;
      followBottom = gap <= STICK_BOTTOM_THRESHOLD_PX;
      capture();
      store.patchView(key, view, { deferStorage: true });
    };

    element.addEventListener("scroll", scrolled, { passive: true });
    window.addEventListener("pagehide", pagehide);
    adjust.current = update;
    send.current = { key, run: () => { forceBottom = true; followBottom = true; update(); } };
    update();

    return () => {
      alive = false;
      // Use the last displayed snapshot; the next selection may already own the DOM.
      if (restored) store.patch(key, { view, ...(displayed ? { left: displayed } : {}) });
      else store.flush(key);
      resize?.disconnect();
      element.removeEventListener("scroll", scrolled);
      window.removeEventListener("pagehide", pagehide);
      adjust.current = null;
      send.current = null;
    };
  }, [key, store]);

  useLayoutEffect(() => {
    if (ready) adjust.current?.();
  }, [key, store, ready, contentSignature]);

  return { viewport, divider, afterSend: () => { if (send.current?.key === key) send.current.run(); } };
}
