import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Columns2, Columns3, Compass, ExternalLink, FileCode2, FolderTree, GitPullRequest, Globe, Layers, MessagesSquare, Monitor, Network, PanelLeft, X } from "lucide-react";
import { EmbeddedBrowserPane } from "@/components/embedded-browser-pane";
import { WorkComputerUsePanel } from "@/components/work-computer-use-panel";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type WorkSplitInspectorTab = "trace" | "diff" | "files" | "preview" | "browser" | "git_pr" | "room" | "artifacts" | "computer";
export type WorkSplitColumns = 2 | 3;

export interface PersistedWorkSplitState {
  open: boolean;
  ratio: number;
  tab: WorkSplitInspectorTab;
  columns?: WorkSplitColumns;
  secondaryTab?: WorkSplitInspectorTab;
  secondaryRatio?: number;
}

export type WorkSplitContext =
  | { kind: "task"; id: string }
  | { kind: "project"; name: string }
  | { kind: "manager"; id: string }
  | string;

const MIN_RATIO = 28;
const MAX_RATIO = 72;
const DEFAULT_RATIO = 50;
const MIN_SECONDARY_RATIO = 20;
const MAX_SECONDARY_RATIO = 42;
const DEFAULT_SECONDARY_RATIO = 30;
const MIN_MIDDLE_RATIO = 22;
const VALID_TABS = new Set<WorkSplitInspectorTab>(["trace", "diff", "files", "preview", "browser", "git_pr", "room", "artifacts", "computer"]);

export function defaultSecondaryInspectorTab(primary: WorkSplitInspectorTab): WorkSplitInspectorTab {
  return primary === "diff" ? "files" : "diff";
}

function clampSecondaryRatio(value: number): number {
  if (!Number.isFinite(value)) return DEFAULT_SECONDARY_RATIO;
  return Math.min(MAX_SECONDARY_RATIO, Math.max(MIN_SECONDARY_RATIO, Math.round(value * 10) / 10));
}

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
  const tab = typeof parsed.tab === "string" && VALID_TABS.has(parsed.tab as WorkSplitInspectorTab)
    ? (parsed.tab as WorkSplitInspectorTab)
    : fallback.tab;
  const base: PersistedWorkSplitState = {
    open: typeof parsed.open === "boolean" ? parsed.open : fallback.open,
    ratio: typeof parsed.ratio === "number" ? clampRatio(parsed.ratio) : fallback.ratio,
    tab,
  };
  if (parsed.columns === 3) {
    base.columns = 3;
    base.secondaryTab = typeof parsed.secondaryTab === "string" && VALID_TABS.has(parsed.secondaryTab as WorkSplitInspectorTab)
      ? (parsed.secondaryTab as WorkSplitInspectorTab)
      : defaultSecondaryInspectorTab(tab);
    base.secondaryRatio = typeof parsed.secondaryRatio === "number"
      ? clampSecondaryRatio(parsed.secondaryRatio)
      : DEFAULT_SECONDARY_RATIO;
  }
  return base;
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
  const nextTab = patch.tab && VALID_TABS.has(patch.tab) ? patch.tab : current.tab;
  const nextColumns: WorkSplitColumns | undefined =
    patch.columns === 3 ? 3 : patch.columns === 2 ? undefined : current.columns;
  const next: PersistedWorkSplitState = {
    open: typeof patch.open === "boolean" ? patch.open : current.open,
    ratio: typeof patch.ratio === "number" ? clampRatio(patch.ratio) : current.ratio,
    tab: nextTab,
  };
  if (nextColumns === 3) {
    next.columns = 3;
    next.secondaryTab = patch.secondaryTab && VALID_TABS.has(patch.secondaryTab)
      ? patch.secondaryTab
      : (current.secondaryTab && VALID_TABS.has(current.secondaryTab)
        ? current.secondaryTab
        : defaultSecondaryInspectorTab(nextTab));
    next.secondaryRatio = typeof patch.secondaryRatio === "number"
      ? clampSecondaryRatio(patch.secondaryRatio)
      : (typeof current.secondaryRatio === "number"
        ? clampSecondaryRatio(current.secondaryRatio)
        : DEFAULT_SECONDARY_RATIO);
  }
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
  { id: "trace", zh: "轨迹", en: "Trace", icon: Network },
  { id: "diff", zh: "代码改动", en: "Diff", icon: FileCode2 },
  { id: "files", zh: "文件与产物", en: "Files", icon: FolderTree },
  { id: "artifacts", zh: "画布产物", en: "Artifacts", icon: Layers },
  { id: "preview", zh: "实时预览", en: "Preview", icon: Globe },
  { id: "browser", zh: "内置浏览器", en: "Browser", icon: Compass },
  { id: "git_pr", zh: "Git & PR", en: "Git & PR", icon: GitPullRequest },
  { id: "room", zh: "协作室", en: "Room", icon: MessagesSquare },
  { id: "computer", zh: "画面实况", en: "Computer Use", icon: Monitor },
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
  tabBadges,
  embeddedBrowserEnabled = false,
}: {
  taskId?: string;
  contextKey?: string;
  left: ReactNode;
  activeTab: WorkSplitInspectorTab;
  onTabChange: (tab: WorkSplitInspectorTab) => void;
  onClose: () => void;
  renderRight: (tab: WorkSplitInspectorTab) => ReactNode;
  initialRatio?: number;
  tabBadges?: Partial<Record<WorkSplitInspectorTab, number>>;
  embeddedBrowserEnabled?: boolean;
}) {
  const { tx } = useWorkLocale();
  const persistenceKey = contextKey
    ? workSplitContextKey(contextKey)
    : (taskId ? workSplitContextKey({ kind: "task", id: taskId }) : "");
  const containerRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ startX: number; startRatio: number; width: number; pointerId: number } | null>(null);
  const secondaryDragRef = useRef<{ startX: number; startRatio: number; width: number; pointerId: number } | null>(null);
  const readInitial = () => (
    persistenceKey ? readWorkSplitContextState(persistenceKey, initialRatio) : {
      open: true,
      ratio: clampRatio(initialRatio),
      tab: activeTab,
    }
  );
  const [ratio, setRatio] = useState(() => readInitial().ratio);
  const [columns, setColumns] = useState<WorkSplitColumns>(() => (readInitial().columns === 3 ? 3 : 2));
  const [secondaryTab, setSecondaryTab] = useState<WorkSplitInspectorTab>(() => (
    readInitial().secondaryTab ?? defaultSecondaryInspectorTab(activeTab)
  ));
  const [secondaryRatio, setSecondaryRatio] = useState(() => (
    readInitial().secondaryRatio ?? DEFAULT_SECONDARY_RATIO
  ));
  const focusedPaneRef = useRef<"left" | "right" | "third" | null>(null);
  const flashTimerRef = useRef<number | null>(null);
  const [flashingPane, setFlashingPane] = useState<"left" | "right" | "third" | null>(null);

  const notifyPaneFocus = useCallback((pane: "left" | "right" | "third") => {
    const prev = focusedPaneRef.current;
    focusedPaneRef.current = pane;
    if (prev !== null && prev !== pane) {
      setFlashingPane(pane);
      if (flashTimerRef.current !== null) window.clearTimeout(flashTimerRef.current);
      flashTimerRef.current = window.setTimeout(() => {
        setFlashingPane(null);
        flashTimerRef.current = null;
      }, 340);
    }
  }, []);

  useEffect(() => () => {
    if (flashTimerRef.current !== null) window.clearTimeout(flashTimerRef.current);
  }, []);

  useEffect(() => {
    const restored = persistenceKey
      ? readWorkSplitContextState(persistenceKey, initialRatio)
      : { open: true, ratio: clampRatio(initialRatio), tab: activeTab };
    setRatio(restored.ratio);
    setColumns(restored.columns === 3 ? 3 : 2);
    setSecondaryTab(restored.secondaryTab ?? defaultSecondaryInspectorTab(activeTab));
    setSecondaryRatio(restored.secondaryRatio ?? DEFAULT_SECONDARY_RATIO);
  }, [persistenceKey, initialRatio]);

  const updateRatio = useCallback((next: number) => {
    const clamped = clampRatio(next);
    setRatio(clamped);
    if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { ratio: clamped });
    }
  }, [persistenceKey]);

  const updateSecondaryRatio = useCallback((next: number) => {
    const clamped = clampSecondaryRatio(next);
    setSecondaryRatio(clamped);
    if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { columns: 3, secondaryRatio: clamped });
    }
  }, [persistenceKey]);

  const handleSetColumns = useCallback((next: WorkSplitColumns) => {
    setColumns(next);
    if (next === 3) {
      const nextSecondary = secondaryTab === activeTab ? defaultSecondaryInspectorTab(activeTab) : secondaryTab;
      setSecondaryTab(nextSecondary);
      if (persistenceKey) {
        writeWorkSplitContextState(persistenceKey, {
          open: true,
          columns: 3,
          secondaryTab: nextSecondary,
          secondaryRatio,
        });
      }
    } else if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { columns: 2 });
    }
  }, [activeTab, persistenceKey, secondaryRatio, secondaryTab]);

  const handleSecondaryTabChange = useCallback((tab: WorkSplitInspectorTab) => {
    setSecondaryTab(tab);
    if (persistenceKey) {
      writeWorkSplitContextState(persistenceKey, { columns: 3, secondaryTab: tab });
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

  const visibleTabs = TABS.filter(
    (tab) => tab.id !== "browser" || embeddedBrowserEnabled || activeTab === "browser" || secondaryTab === "browser",
  );

  const renderInspectorTab = useCallback((tab: WorkSplitInspectorTab) => {
    if (tab === "computer") {
      return <WorkComputerUsePanel taskId={taskId} />;
    }
    if (tab === "browser") {
      return <EmbeddedBrowserPane worktreeKey={persistenceKey || taskId || "default"} taskId={taskId} />;
    }
    return renderRight(tab);
  }, [persistenceKey, renderRight, taskId]);

  const effectiveLeftRatio = columns === 3
    ? Math.min(ratio, Math.max(MIN_RATIO, 100 - secondaryRatio - MIN_MIDDLE_RATIO))
    : ratio;

  return (
    <div
      ref={containerRef}
      data-work-split-pane=""
      data-split-columns={String(columns)}
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden md:flex-row"
    >
      <div
        data-work-split-left=""
        data-pane-focus-flash={flashingPane === "left" ? "true" : undefined}
        onFocusCapture={() => notifyPaneFocus("left")}
        onPointerDownCapture={() => notifyPaneFocus("left")}
        className={cn(
          "flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden md:flex-none",
          flashingPane === "left" && "pane-focus-flash",
        )}
        style={{ flexBasis: `${effectiveLeftRatio}%` }}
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
        data-pane-focus-flash={flashingPane === "right" ? "true" : undefined}
        onFocusCapture={() => notifyPaneFocus("right")}
        onPointerDownCapture={() => notifyPaneFocus("right")}
        aria-label={tx("分屏检查器", "Split inspector")}
        className={cn(
          "flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden border-t border-border bg-background md:border-l md:border-t-0",
          flashingPane === "right" && "pane-focus-flash",
        )}
      >
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/80 bg-muted/25 px-3 py-1.5">
          <div className="flex min-w-0 items-center gap-1.5 overflow-x-auto">
            {columns === 3 ? (
              <Columns3 className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />
            ) : (
              <Columns2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            )}
            <div role="tablist" aria-label={tx("检查器视图", "Inspector views")} className="inline-flex shrink-0 rounded-md border border-border/80 bg-background/80 p-0.5">
              {visibleTabs.map((tab) => {
                const Icon = tab.icon;
                const selected = activeTab === tab.id;
                const badgeCount = tabBadges?.[tab.id] ?? 0;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    data-split-tab={tab.id}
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
                    {badgeCount > 0 && (
                      <span
                        data-split-tab-badge={tab.id}
                        className="ml-0.5 rounded-full bg-primary/15 px-1.5 py-0 text-[10px] font-semibold tabular-nums text-primary"
                      >
                        {badgeCount}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <div
              role="group"
              data-split-layout-presets=""
              aria-label={tx("分栏布局预设", "Split layout presets")}
              className="inline-flex items-center rounded-md border border-border/80 bg-background/80 p-0.5"
            >
              <button
                type="button"
                data-split-preset="1"
                aria-pressed={false}
                aria-label={tx("单栏模式", "Single column")}
                title={tx("切换为单栏专注模式", "Switch to single column")}
                onClick={handleClose}
                className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <PanelLeft className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
              <button
                type="button"
                data-split-preset="2"
                aria-pressed={columns === 2}
                aria-label={tx("双栏分屏", "2-column split")}
                title={tx("双栏分屏（对话 + 检查器）", "2-column split (Conversation + Inspector)")}
                onClick={() => handleSetColumns(2)}
                className={cn(
                  "flex h-6 w-6 items-center justify-center rounded transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  columns === 2
                    ? "bg-primary/15 text-primary"
                    : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <Columns2 className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
              <button
                type="button"
                data-split-preset="3"
                aria-pressed={columns === 3}
                aria-label={tx("宽屏三栏分屏", "Wide 3-column split")}
                title={tx("宽屏三栏分屏（≥1280px 并排展示主副检查器）", "Wide 3-column split (shows secondary inspector side-by-side at ≥1280px)")}
                onClick={() => handleSetColumns(columns === 3 ? 2 : 3)}
                className={cn(
                  "flex h-6 w-6 items-center justify-center rounded transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  columns === 3
                    ? "bg-primary/15 text-primary"
                    : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <Columns3 className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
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
          {renderInspectorTab(activeTab)}
        </div>
      </section>

      {columns === 3 && (
        <>
          <div
            role="separator"
            data-work-split-separator="secondary"
            aria-orientation="vertical"
            aria-label={tx("调整第三栏比例", "Resize third pane")}
            aria-valuemin={MIN_SECONDARY_RATIO}
            aria-valuemax={MAX_SECONDARY_RATIO}
            aria-valuenow={Math.round(secondaryRatio)}
            tabIndex={0}
            onPointerDown={(event) => {
              if (event.button !== 0) return;
              event.preventDefault();
              const width = containerRef.current?.getBoundingClientRect().width || 1;
              secondaryDragRef.current = {
                startX: event.clientX,
                startRatio: secondaryRatio,
                width,
                pointerId: event.pointerId,
              };
              try {
                event.currentTarget.setPointerCapture?.(event.pointerId);
              } catch {
                // Pointer move still updates when pointer capture is unavailable.
              }
            }}
            onPointerMove={(event) => {
              const start = secondaryDragRef.current;
              if (!start || event.pointerId !== start.pointerId) return;
              const deltaPct = ((start.startX - event.clientX) / Math.max(1, start.width)) * 100;
              updateSecondaryRatio(start.startRatio + deltaPct);
            }}
            onPointerUp={(event) => {
              if (secondaryDragRef.current?.pointerId === event.pointerId) secondaryDragRef.current = null;
            }}
            onKeyDown={(event) => {
              if (event.key === "ArrowLeft") {
                event.preventDefault();
                updateSecondaryRatio(secondaryRatio + 3);
              } else if (event.key === "ArrowRight") {
                event.preventDefault();
                updateSecondaryRatio(secondaryRatio - 3);
              } else if (event.key === "Home") {
                event.preventDefault();
                updateSecondaryRatio(MIN_SECONDARY_RATIO);
              } else if (event.key === "End") {
                event.preventDefault();
                updateSecondaryRatio(MAX_SECONDARY_RATIO);
              }
            }}
            className="hidden w-1.5 shrink-0 cursor-col-resize touch-none bg-border/80 transition-colors hover:bg-primary/40 focus-visible:bg-primary/50 focus-visible:outline-none xl:block"
          />

          <section
            data-work-split-third=""
            data-pane-focus-flash={flashingPane === "third" ? "true" : undefined}
            onFocusCapture={() => notifyPaneFocus("third")}
            onPointerDownCapture={() => notifyPaneFocus("third")}
            aria-label={tx("第三栏分屏检查器", "Secondary split inspector")}
            className={cn(
              "hidden min-h-0 min-w-0 flex-none flex-col overflow-hidden border-l border-border bg-background xl:flex",
              flashingPane === "third" && "pane-focus-flash",
            )}
            style={{ flexBasis: `${secondaryRatio}%` }}
          >
            <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/80 bg-muted/25 px-2.5 py-1.5">
              <div
                role="tablist"
                aria-label={tx("副检查器视图", "Secondary inspector views")}
                className="inline-flex min-w-0 overflow-x-auto rounded-md border border-border/80 bg-background/80 p-0.5"
              >
                {visibleTabs.map((tab) => {
                  const Icon = tab.icon;
                  const selected = secondaryTab === tab.id;
                  const badgeCount = tabBadges?.[tab.id] ?? 0;
                  return (
                    <button
                      key={tab.id}
                      type="button"
                      role="tab"
                      data-secondary-tab={tab.id}
                      aria-selected={selected}
                      onClick={() => handleSecondaryTabChange(tab.id)}
                      className={cn(
                        "inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-xs font-medium transition-colors",
                        selected
                          ? "bg-primary/15 text-primary"
                          : "text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                      <span>{tx(tab.zh, tab.en)}</span>
                      {badgeCount > 0 && (
                        <span className="ml-0.5 rounded-full bg-primary/15 px-1 py-0 text-[10px] font-semibold tabular-nums text-primary">
                          {badgeCount}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
              <button
                type="button"
                aria-label={tx("关闭第三栏", "Close third column")}
                title={tx("关闭第三栏，返回双栏分屏", "Close third column and return to 2-column split")}
                onClick={() => handleSetColumns(2)}
                className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
            <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
              {renderInspectorTab(secondaryTab)}
            </div>
          </section>
        </>
      )}
    </div>
  );
}
