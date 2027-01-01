import { useCallback, useEffect, useRef, useState } from "react";

export const WORK_DRAFT_KEY_PREFIX = "looper.work.draft.v2:";
export const WORK_DRAFT_INDEX_KEY = "looper.work.draft.v2:__index";
export const WORK_DRAFT_MAX_ENTRIES = 50;
export const WORK_DRAFT_MAX_BYTES = 32 * 1024;
export const WORK_DRAFT_THROTTLE_MS = 250;

export interface DraftStorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

interface DraftIndexEntry {
  scope: string;
  updatedAt: number;
}

function defaultStorage(): DraftStorageLike | null {
  try {
    return typeof window !== "undefined" && window.localStorage ? window.localStorage : null;
  } catch {
    return null;
  }
}

export function workDraftStorageKey(scopeKey: string): string {
  return `${WORK_DRAFT_KEY_PREFIX}${scopeKey.trim()}`;
}

function clampDraftText(text: string): string {
  if (text.length <= WORK_DRAFT_MAX_BYTES) return text;
  return text.slice(0, WORK_DRAFT_MAX_BYTES);
}

function readIndex(storage: DraftStorageLike): DraftIndexEntry[] {
  try {
    const raw = storage.getItem(WORK_DRAFT_INDEX_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const out: DraftIndexEntry[] = [];
    const seen = new Set<string>();
    for (const item of parsed) {
      if (!item || typeof item !== "object") continue;
      const rec = item as { scope?: unknown; updatedAt?: unknown };
      if (typeof rec.scope !== "string" || !rec.scope.trim() || seen.has(rec.scope)) continue;
      seen.add(rec.scope);
      out.push({
        scope: rec.scope,
        updatedAt: typeof rec.updatedAt === "number" && Number.isFinite(rec.updatedAt) ? rec.updatedAt : 0,
      });
    }
    return out;
  } catch {
    return [];
  }
}

function writeIndex(storage: DraftStorageLike, entries: DraftIndexEntry[]): void {
  try {
    if (entries.length === 0) {
      storage.removeItem(WORK_DRAFT_INDEX_KEY);
    } else {
      storage.setItem(WORK_DRAFT_INDEX_KEY, JSON.stringify(entries));
    }
  } catch {
    // Ignore quota or restricted storage errors.
  }
}

export function readWorkDraft(
  scopeKey: string,
  storage: DraftStorageLike | null = defaultStorage(),
): string {
  const normalized = scopeKey.trim();
  if (!normalized || !storage) return "";
  try {
    return storage.getItem(workDraftStorageKey(normalized)) ?? "";
  } catch {
    return "";
  }
}

export function writeWorkDraft(
  scopeKey: string,
  value: string,
  storage: DraftStorageLike | null = defaultStorage(),
  now = Date.now(),
): void {
  const normalized = scopeKey.trim();
  if (!normalized || !storage) return;
  const fullKey = workDraftStorageKey(normalized);

  if (!value) {
    try {
      storage.removeItem(fullKey);
    } catch {
      // Ignore storage errors.
    }
    const nextIdx = readIndex(storage).filter((entry) => entry.scope !== normalized);
    writeIndex(storage, nextIdx);
    return;
  }

  const bounded = clampDraftText(value);
  try {
    storage.setItem(fullKey, bounded);
  } catch {
    return;
  }

  const existing = readIndex(storage).filter((entry) => entry.scope !== normalized);
  const updated: DraftIndexEntry[] = [{ scope: normalized, updatedAt: now }, ...existing];
  if (updated.length > WORK_DRAFT_MAX_ENTRIES) {
    const evicted = updated.slice(WORK_DRAFT_MAX_ENTRIES);
    for (const item of evicted) {
      try {
        storage.removeItem(workDraftStorageKey(item.scope));
      } catch {
        // Ignore eviction errors.
      }
    }
    writeIndex(storage, updated.slice(0, WORK_DRAFT_MAX_ENTRIES));
  } else {
    writeIndex(storage, updated);
  }
}

export function clearWorkDraft(
  scopeKey: string,
  storage: DraftStorageLike | null = defaultStorage(),
): void {
  writeWorkDraft(scopeKey, "", storage);
}

export function listWorkDraftScopes(
  storage: DraftStorageLike | null = defaultStorage(),
): string[] {
  if (!storage) return [];
  return readIndex(storage).map((entry) => entry.scope);
}

/**
 * React hook for per-session composer draft persistence in `localStorage`.
 * Throttles writes to 250ms while typing, flushes immediately on clear/unmount,
 * and restores automatically on reconnect/soft reload.
 */
export function usePersistedDraft(
  scopeKey: string,
  options: { throttleMs?: number; storage?: DraftStorageLike | null } = {},
): [string, (next: string) => void, () => void] {
  const throttleMs = options.throttleMs ?? WORK_DRAFT_THROTTLE_MS;
  const storageRef = useRef<DraftStorageLike | null>(
    options.storage !== undefined ? options.storage : defaultStorage(),
  );
  if (options.storage !== undefined) {
    storageRef.current = options.storage;
  }

  const [value, setValueState] = useState<string>(() => readWorkDraft(scopeKey, storageRef.current));
  const latestRef = useRef({ scopeKey, value });
  latestRef.current = { scopeKey, value };
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const flushPending = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
      writeWorkDraft(latestRef.current.scopeKey, latestRef.current.value, storageRef.current);
    }
  }, []);

  // Reload draft when switching scopeKey; flush any pending write for the previous scope first.
  const prevScopeRef = useRef(scopeKey);
  useEffect(() => {
    if (prevScopeRef.current !== scopeKey) {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
        writeWorkDraft(prevScopeRef.current, latestRef.current.value, storageRef.current);
      }
      prevScopeRef.current = scopeKey;
      setValueState(readWorkDraft(scopeKey, storageRef.current));
    }
  }, [scopeKey]);

  useEffect(() => () => flushPending(), [flushPending]);

  const setValue = useCallback(
    (next: string) => {
      setValueState(next);
      latestRef.current = { scopeKey, value: next };
      if (!next) {
        if (timerRef.current !== null) {
          clearTimeout(timerRef.current);
          timerRef.current = null;
        }
        writeWorkDraft(scopeKey, "", storageRef.current);
        return;
      }
      if (throttleMs <= 0) {
        writeWorkDraft(scopeKey, next, storageRef.current);
        return;
      }
      if (timerRef.current === null) {
        timerRef.current = setTimeout(() => {
          timerRef.current = null;
          writeWorkDraft(latestRef.current.scopeKey, latestRef.current.value, storageRef.current);
        }, throttleMs);
      }
    },
    [scopeKey, throttleMs],
  );

  const clear = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    setValueState("");
    latestRef.current = { scopeKey, value: "" };
    writeWorkDraft(scopeKey, "", storageRef.current);
  }, [scopeKey]);

  return [value, setValue, clear];
}
