import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Columns2, ExternalLink, FileCode2, FolderTree, GitPullRequest, Globe, MessagesSquare, X } from "lucide-react";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type WorkSplitInspectorTab = "diff" | "files" | "preview" | "git_pr" | "room";

export interface PersistedWorkSplitState {
  open: boolean;
  ratio: number;
  tab: WorkSplitInspectorTab;
}

export type WorkSplitContext =
  | { kind: "task"; id: string }
  | { kind: "project"; name: string }
  | { kind: "manager"; id: string }
  | string;

const MIN_RATIO = 28;
const MAX_RATIO = 72;
const DEFAULT_RATIO = 50;
const VALID_TABS = new Set<WorkSplitInspectorTab>(["diff", "files", "preview", "git_pr", "room"]);

export const WORK_SPLIT_LRU_KEY = "looper.work.split.lru.v1";
export const WORK_SPLIT_LRU_MAX = 30;

interface SplitLruEntry {
  key: string;
  state: PersistedWorkSplitState;
}

function clampRatio(value: number): number {
  if (!Number.isFinite(value)) return DEFAULT_RATIO;
  return Math.min(MAX_RATIO, Math.max(MIN_RATIO, Math.round(value * 10) / 10));
}

function sanitizeSplitState(
  raw: unknown,
  defaultRatio = DEFAULT_RATIO,
): PersistedWorkSplitState {
  const fallback: PersistedWorkSplitState = { open: false, ratio: clampRatio(defaultRatio), tab: "files" };
  if (!raw || typeof raw !== "object") return fallback;
  const parsed = raw as Partial<PersistedWorkSplitState>;
  return {
    open: typeof parsed.open === "boolean" ? parsed.open : fallback.open,
    ratio: typeof parsed.ratio === "number" ? clampRatio(parsed.ratio) : fallback.ratio,
    tab: typeof parsed.tab === "string" && VALID_TABS.has(parsed.tab as WorkSplitInspectorTab)
      ? (parsed.tab as WorkSplitInspectorTab)
      : fallback.tab,
  };
}

export function workSplitStorageKey(taskId: string): string {
  return `looper.work.split.${taskId}`;
}

export function workSplitContextKey(context: WorkSplitContext): string {
  if (typeof context === "string") {
    const trimmed = context.trim();
    if (!trimmed) return "";
    if (/^(task|project|manager):/.test(trimmed)) return trimmed;
    return `task:${trimmed}`;
  }
  if (context.kind === "task") return context.id.trim() ? `task:${context.id.trim()}` : "";
  if (context.kind === "project") return context.name.trim() ? `project:${context.name.trim()}` : "";
  return context.id.trim() ? `manager:${context.id.trim()}` : "";
}

function readSplitLru(): SplitLruEntry[] {
  try {
    const raw = window.localStorage.getItem(WORK_SPLIT_LRU_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    const out: SplitLruEntry[] = [];
    const seen = new Set<string>();
    for (const item of parsed) {
      if (!item || typeof item !== "object") continue;
      const rec = item as { key?: unknown; state?: unknown };
      if (typeof rec.key !== "string" || !rec.key.trim() || seen.has(rec.key)) continue;
      seen.add(rec.key);
      out.push({ key: rec.key, state: sanitizeSplitState(rec.state) });
      if (out.length >= WORK_SPLIT_LRU_MAX) break;
    }
    return out;
  } catch {
    return [];
  }
}

function writeSplitLru(entries: SplitLruEntry[]): void {
  try {
    window.localStorage.setItem(
      WORK_SPLIT_LRU_KEY,
      JSON.stringify(entries.slice(0, WORK_SPLIT_LRU_MAX)),
    );
  } catch {
    // Ignore storage failures in private browsing or restricted environments.
  }
}

function readLegacyTaskSplit(rawKey: string, defaultRatio: number): PersistedWorkSplitState | null {
  const bareTaskId = rawKey.startsWith("task:") ? rawKey.slice("task:".length) : rawKey;
  if (!bareTaskId) return null;
  try {
    const raw = window.localStorage.getItem(workSplitStorageKey(bareTaskId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object") return null;
    return sanitizeSplitState(parsed, defaultRatio);
  } catch {
    return null;
  }
}

export function readWorkSplitContextState(
  context: WorkSplitContext,
  defaultRatio = DEFAULT_RATIO,
): PersistedWorkSplitState {
  const fallback: PersistedWorkSplitState = { open: false, ratio: clampRatio(defaultRatio), tab: "files" };
  const key = workSplitContextKey(context);
  if (!key) return fallback;
  const entries = readSplitLru();
  const hit = entries.find((entry) => entry.key === key);
  if (hit) return { ...hit.state };
  if (key.startsWith("task:")) {
    const legacy = readLegacyTaskSplit(key, defaultRatio);
    if (legacy) return legacy;
  }
  return fallback;
}

export function writeWorkSplitContextState(
  context: WorkSplitContext,
  patch: Partial<PersistedWorkSplitState>,
): PersistedWorkSplitState {
  const key = workSplitContextKey(context);
  const current = readWorkSplitContextState(key);
  const next: PersistedWorkSplitState = {
    open: typeof patch.open === "boolean" ? patch.open : current.open,
    ratio: typeof patch.ratio === "number" ? clampRatio(patch.ratio) : current.ratio,
    tab: patch.tab && VALID_TABS.has(patch.tab) ? patch.tab : current.tab,
  };
  if (!key) return next;
  const rest = readSplitLru().filter((entry) => entry.key !== key);
  writeSplitLru([{ key, state: next }, ...rest]);
  return next;
}

export function listPersistedWorkSplitContexts(): string[] {
  return readSplitLru().map((entry) => entry.key);
}

/** Backwards-compatible wrapper accepting a bare taskId or prefixed contextKey (`task:`/`project:`/`manager:`). */
export function readWorkSplitState(taskId: string, defaultRatio = DEFAULT_RATIO): PersistedWorkSplitState {
  return readWorkSplitContextState(taskId, defaultRatio);
}

/** Backwards-compatible wrapper accepting a bare taskId or prefixed contextKey (`task:`/`project:`/`manager:`). */
export function writeWorkSplitState(
  taskId: string,
  patch: Partial<PersistedWorkSplitState>,
): PersistedWorkSplitState {
  return writeWorkSplitContextState(taskId, patch);
}

export function popOutCurrentWindow(): void {
  const desktop = (window as unknown as {
    looperDesktop?: { popOutWindow?: (opts: { hash: string }) => unknown };
  }).looperDesktop;
  if (typeof desktop?.popOutWindow === "function") {
    desktop.popOutWindow({ hash: window.location.hash });
    return;
  }
  window.open(window.location.href, "_blank");
}

const TABS: { id: WorkSplitInspectorTab; zh: string; en: string; icon: typeof FileCode2 }[] = [
  { id: "diff", zh: "代码改动", en: "Diff", icon: FileCode2 },
  { id: "files", zh: "文件与产物", en: "Files", icon: FolderTree },
  { id: "preview", zh: "实时预览", en: "Preview", icon: Globe },
  { id: "git_pr", zh: "Git & PR", en: "Git & PR", icon: GitPullRequest },
  { id: "room", zh: "协作室", en: "Room", icon: MessagesSquare },
];

/**
 * Dual-column resizable split-pane workbench:
 * left shows the live conversation, right shows an inspector panel
 * switching between diff, workspace file explorer, live web preview, Git & PR, and room.
 */
export function WorkSplitPane({
  taskId,
  contextKey,
  left,
  activeTab,
  onTabChange,
  onClose,
  renderRight,
  initialRatio = DEFAULT_RATIO,
}: {
  taskId?: string;
  contextKey?: string;
  left: ReactNode;
  activeTab: WorkSplitInspectorTab;
  onTabChange: (tab: WorkSplitInspectorTab) => void;
  onClose: () => void;
  renderRight: (tab: WorkSplitInspectorTab) => ReactNode;
  initialRatio?: number;
}) {
  const { tx } = useWorkLocale();
  const persistenceKey = contextKey
    ? workSplitContextKey(contextKey)
    : (taskId ? workSplitContextKey({ kind: "task", id: taskId }) : "");
  const containerRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ startX: number; startRatio: number; width: number; pointerId: number } | null>(null);
  const [ratio, setRatio] = useState(() => (
    persistenceKey ? readWorkSplitContextState(persistenceKey, initialRatio).ratio : clampRatio(initialRatio)
  ));

  useEffect(() => {
    setRatio(persistenceKey ? readWorkSplitContextState(persistenceKey, initialRatio).ratio : clampRatio(initialRatio));
  }, [persistenceKey, initialRatio]);

  const updateRatio = useCallback((next: number) => {
    const clamped = clampRatio(next);
    setRatio(clamped);
    if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { ratio: clamped });
    }
  }, [persistenceKey]);

  const handleTabChange = useCallback((tab: WorkSplitInspectorTab) => {
    if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { tab });
    }
    onTabChange(tab);
  }, [persistenceKey, onTabChange]);

  const handleClose = useCallback(() => {
    if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { open: false });
    }
    onClose();
  }, [persistenceKey, onClose]);

  return (
    <div
      ref={containerRef}
      data-work-split-pane=""
      className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row"
    >
      <div
        data-work-split-left=""
        className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-none"
        style={{ flexBasis: `${ratio}%` }}
      >
        {left}
      </div>

      <div
        role="separator"
        aria-orientation="vertical"
        aria-label={tx("调整分屏比例", "Resize split pane")}
        aria-valuemin={MIN_RATIO}
        aria-valuemax={MAX_RATIO}
        aria-valuenow={Math.round(ratio)}
        tabIndex={0}
        onPointerDown={(event) => {
          if (event.button !== 0) return;
          event.preventDefault();
          const width = containerRef.current?.getBoundingClientRect().width || 1;
          dragRef.current = { startX: event.clientX, startRatio: ratio, width, pointerId: event.pointerId };
          try {
            event.currentTarget.setPointerCapture?.(event.pointerId);
          } catch {
            // Pointer move still updates when pointer capture is unavailable.
          }
        }}
        onPointerMove={(event) => {
          const start = dragRef.current;
          if (!start || event.pointerId !== start.pointerId) return;
          const deltaPct = ((event.clientX - start.startX) / Math.max(1, start.width)) * 100;
          updateRatio(start.startRatio + deltaPct);
        }}
        onPointerUp={(event) => {
          if (dragRef.current?.pointerId === event.pointerId) dragRef.current = null;
        }}
        onKeyDown={(event) => {
          if (event.key === "ArrowLeft") {
            event.preventDefault();
            updateRatio(ratio - 3);
          } else if (event.key === "ArrowRight") {
            event.preventDefault();
            updateRatio(ratio + 3);
          } else if (event.key === "Home") {
            event.preventDefault();
            updateRatio(MIN_RATIO);
          } else if (event.key === "End") {
            event.preventDefault();
            updateRatio(MAX_RATIO);
          }
        }}
        className="hidden w-1.5 shrink-0 cursor-col-resize touch-none bg-border/80 transition-colors hover:bg-primary/40 focus-visible:bg-primary/50 focus-visible:outline-none md:block"
      />

      <section
        data-work-split-right=""
        aria-label={tx("分屏检查器", "Split inspector")}
        className="flex min-h-0 min-w-0 flex-1 flex-col border-t border-border bg-background md:border-l md:border-t-0"
      >
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/80 bg-muted/25 px-3 py-1.5">
          <div className="flex min-w-0 items-center gap-1.5">
            <Columns2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <div role="tablist" aria-label={tx("检查器视图", "Inspector views")} className="inline-flex rounded-md border border-border/80 bg-background/80 p-0.5">
              {TABS.map((tab) => {
                const Icon = tab.icon;
                const selected = activeTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={selected}
                    onClick={() => handleTabChange(tab.id)}
                    className={cn(
                      "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium transition-colors",
                      selected
                        ? "bg-primary/15 text-primary"
                        : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                    <span>{tx(tab.zh, tab.en)}</span>
                  </button>
                );
              })}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              aria-label={tx("独立窗口打开", "Pop out window")}
              title={tx("在独立窗口中打开 (Pop out)", "Open in separate window")}
              onClick={popOutCurrentWindow}
              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            <button
              type="button"
              aria-label={tx("关闭分屏", "Close split pane")}
              title={tx("关闭分屏", "Close split pane")}
              onClick={handleClose}
              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {renderRight(activeTab)}
        </div>
      </section>
    </div>
  );
}
