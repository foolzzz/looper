import { useEffect, type ReactNode } from "react";
import {
  Columns2,
  Compass,
  Cpu,
  FileCode2,
  GitBranch,
  GitPullRequest,
  LayoutGrid,
  MessageSquare,
  RefreshCw,
  Square,
  Terminal,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { useWorkLocale } from "@/lib/i18n";
import {
  useWorkbenchPaneStore,
  WORKBENCH_PANE_IDS,
  type WorkbenchLayoutMode,
  type WorkbenchPaneId,
} from "@/lib/workbench-pane-store";
import { cn } from "@/lib/utils";

export const WORKBENCH_FOCUS_PANE_EVENT = "looper:focus-pane";
export const WORKBENCH_TOGGLE_DIFF_EVENT = "looper:toggle-live-diff";
export const WORKBENCH_JUMP_DIFF_EVENT = "looper:jump-to-diff";

export interface WorkbenchPrCiStatus {
  label: string;
  tone: "default" | "success" | "warning" | "destructive";
  url?: string | null;
}

export interface WorkbenchFourPaneShellProps {
  worktreeKey: string;
  initialPane?: WorkbenchPaneId;
  branch?: string | null;
  changedFileCount?: number | null;
  openCommentCount?: number;
  activeWorkerCount?: number;
  prCiStatus?: WorkbenchPrCiStatus | null;
  onRefreshDiff?: () => void;
  onOpenCommandPalette?: () => void;
  renderChat: () => ReactNode;
  renderDiff: () => ReactNode;
  renderTerminal: () => ReactNode;
  renderBrowser: () => ReactNode;
  className?: string;
}

const PANE_META: Record<
  WorkbenchPaneId,
  { zh: string; en: string; shortcut: string; icon: typeof MessageSquare }
> = {
  chat: { zh: "对话", en: "Chat", shortcut: "1", icon: MessageSquare },
  diff: { zh: "Live Diff", en: "Live Diff", shortcut: "2", icon: FileCode2 },
  terminal: { zh: "终端", en: "Terminal", shortcut: "3", icon: Terminal },
  browser: { zh: "浏览器", en: "Browser", shortcut: "4", icon: Compass },
};

const LAYOUT_META: { id: WorkbenchLayoutMode; zh: string; en: string; icon: typeof Square }[] = [
  { id: "single", zh: "单屏", en: "Single", icon: Square },
  { id: "split-2", zh: "双分屏", en: "Split", icon: Columns2 },
  { id: "grid-4", zh: "四分屏", en: "4-Pane", icon: LayoutGrid },
];

/**
 * 4-Pane Keep-Alive Worktree Workbench shell.
 *
 * Composes Chat, Live Diff, Terminal, and Embedded Browser inside a Worktree
 * workspace. Once a pane is opened for the active worktree, it remains mounted
 * in the DOM and is toggled via CSS (`hidden`) when switching between Single,
 * Split-2, and 4-Pane Grid layouts so scroll positions, terminal buffers,
 * browser state, and composer drafts are NEVER lost.
 */
export function WorkbenchFourPaneShell({
  worktreeKey,
  initialPane,
  branch,
  changedFileCount,
  openCommentCount = 0,
  activeWorkerCount = 0,
  prCiStatus,
  onRefreshDiff,
  onOpenCommandPalette,
  renderChat,
  renderDiff,
  renderTerminal,
  renderBrowser,
  className,
}: WorkbenchFourPaneShellProps) {
  const { tx } = useWorkLocale();
  const {
    layout,
    visiblePanes,
    focusedPane,
    mountedPanes,
    focusPane,
    togglePane,
    setLayout,
  } = useWorkbenchPaneStore(worktreeKey, initialPane);

  // Listen for Track C Desktop IPC / custom workbench events.
  useEffect(() => {
    const onFocusPane = (ev: Event) => {
      const detail = (ev as CustomEvent<{ pane?: WorkbenchPaneId; layout?: WorkbenchLayoutMode }>).detail;
      if (detail?.layout) {
        setLayout(detail.layout);
      }
      if (detail?.pane && WORKBENCH_PANE_IDS.includes(detail.pane)) {
        focusPane(detail.pane);
      }
    };
    const onToggleDiff = () => {
      togglePane("diff");
    };
    const onJumpDiff = (ev: Event) => {
      const detail = (ev as CustomEvent<{ worktreeKey?: string }>).detail;
      if (!detail?.worktreeKey || detail.worktreeKey === worktreeKey) {
        focusPane("diff");
      }
    };
    window.addEventListener(WORKBENCH_FOCUS_PANE_EVENT, onFocusPane);
    window.addEventListener(WORKBENCH_TOGGLE_DIFF_EVENT, onToggleDiff);
    window.addEventListener(WORKBENCH_JUMP_DIFF_EVENT, onJumpDiff);
    return () => {
      window.removeEventListener(WORKBENCH_FOCUS_PANE_EVENT, onFocusPane);
      window.removeEventListener(WORKBENCH_TOGGLE_DIFF_EVENT, onToggleDiff);
      window.removeEventListener(WORKBENCH_JUMP_DIFF_EVENT, onJumpDiff);
    };
  }, [focusPane, setLayout, togglePane, worktreeKey]);

  const renderPaneBody = (pane: WorkbenchPaneId): ReactNode => {
    switch (pane) {
      case "chat":
        return renderChat();
      case "diff":
        return renderDiff();
      case "terminal":
        return renderTerminal();
      case "browser":
        return renderBrowser();
    }
  };

  const gridClass =
    layout === "grid-4"
      ? "grid grid-cols-1 grid-rows-4 gap-px bg-border/70 lg:grid-cols-2 lg:grid-rows-2"
      : layout === "split-2"
        ? "grid grid-cols-1 gap-px bg-border/70 lg:grid-cols-2"
        : "flex flex-col";

  return (
    <section
      data-workbench-four-pane={worktreeKey}
      data-workbench-layout={layout}
      aria-label={tx("Worktree 四分屏工作台", "Worktree 4-pane workbench")}
      className={cn("flex h-full min-h-0 flex-1 flex-col overflow-hidden bg-background", className)}
    >
      {/* Worktree header bar */}
      <header
        data-workbench-header=""
        className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/70 px-3 py-1.5 text-xs"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {branch && (
            <span
              data-workbench-branch=""
              title={branch}
              className="inline-flex max-w-[14rem] items-center gap-1 truncate rounded-md border border-border/70 bg-background/80 px-2 py-0.5 font-mono text-[11px] font-medium text-foreground"
            >
              <GitBranch className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
              <span className="truncate">{branch}</span>
            </span>
          )}

          {typeof changedFileCount === "number" && (
            <button
              type="button"
              data-workbench-changed-files=""
              onClick={() => focusPane("diff")}
              className="inline-flex items-center gap-1 rounded-md border border-border/70 bg-background/80 px-2 py-0.5 font-mono text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <FileCode2 className="h-3 w-3 shrink-0 text-warning" aria-hidden="true" />
              <span className="tabular-nums">
                {tx(`${changedFileCount} 改动`, `${changedFileCount} changed`)}
              </span>
              {openCommentCount > 0 && (
                <span className="rounded-full bg-primary/15 px-1 text-[10px] font-semibold text-primary">
                  {openCommentCount}
                </span>
              )}
            </button>
          )}

          {prCiStatus && (
            prCiStatus.url ? (
              <a
                href={prCiStatus.url}
                target="_blank"
                rel="noreferrer"
                data-workbench-pr-ci=""
                className="inline-flex items-center gap-1"
              >
                <Badge variant={prCiStatus.tone} className="gap-1 text-[10px]">
                  <GitPullRequest className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span>{prCiStatus.label}</span>
                </Badge>
              </a>
            ) : (
              <Badge variant={prCiStatus.tone} data-workbench-pr-ci="" className="gap-1 text-[10px]">
                <GitPullRequest className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span>{prCiStatus.label}</span>
              </Badge>
            )
          )}

          {activeWorkerCount > 0 && (
            <Badge
              variant="secondary"
              data-workbench-worker-count=""
              className="gap-1 font-mono text-[10px] tabular-nums"
            >
              <Cpu className="h-3 w-3 shrink-0 text-primary" aria-hidden="true" />
              <span>
                {tx(`${activeWorkerCount} 活跃 Worker`, `${activeWorkerCount} active`)}
              </span>
            </Badge>
          )}
        </div>

        {/* Pane toggles + Layout switcher + Quick actions */}
        <div className="flex flex-wrap items-center gap-1.5">
          <div
            role="group"
            aria-label={tx("切换工作台面板", "Toggle workbench panes")}
            className="inline-flex items-center rounded-md border border-border/80 bg-background/80 p-0.5"
          >
            {WORKBENCH_PANE_IDS.map((pane) => {
              const meta = PANE_META[pane];
              const Icon = meta.icon;
              const isVisible = visiblePanes.includes(pane);
              const isFocused = focusedPane === pane;
              return (
                <button
                  key={pane}
                  type="button"
                  data-workbench-pane-toggle={pane}
                  aria-pressed={isVisible}
                  title={`${tx(meta.zh, meta.en)} (⌘${meta.shortcut})`}
                  onClick={() => togglePane(pane)}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded px-2 text-[11px] transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-9",
                    isVisible
                      ? isFocused
                        ? "bg-primary/15 font-medium text-primary"
                        : "bg-accent/70 font-medium text-foreground"
                      : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
                  )}
                >
                  <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span className="hidden sm:inline">{tx(meta.zh, meta.en)}</span>
                </button>
              );
            })}
          </div>

          <div
            role="group"
            aria-label={tx("布局模式", "Layout mode")}
            className="inline-flex items-center rounded-md border border-border/80 bg-background/80 p-0.5"
          >
            {LAYOUT_META.map(({ id, zh, en, icon: Icon }) => {
              const active = layout === id;
              return (
                <button
                  key={id}
                  type="button"
                  data-workbench-layout-btn={id}
                  aria-pressed={active}
                  title={tx(zh, en)}
                  onClick={() => setLayout(id)}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded px-1.5 text-[11px] transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-9",
                    active
                      ? "bg-primary/15 font-medium text-primary"
                      : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
                  )}
                >
                  <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span className="hidden xl:inline">{tx(zh, en)}</span>
                </button>
              );
            })}
          </div>

          {onRefreshDiff && (
            <button
              type="button"
              data-workbench-refresh-diff=""
              aria-label={tx("刷新 Diff", "Refresh diff")}
              title={tx("刷新 Diff", "Refresh diff")}
              onClick={onRefreshDiff}
              className="flex h-6 w-6 items-center justify-center rounded-md border border-border/70 bg-background/80 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-9 pointer-coarse:w-9"
            >
              <RefreshCw className="h-3 w-3" aria-hidden="true" />
            </button>
          )}

          {onOpenCommandPalette && (
            <button
              type="button"
              data-workbench-open-palette=""
              onClick={onOpenCommandPalette}
              className="hidden h-6 items-center gap-1 rounded-md border border-border/70 bg-background/80 px-1.5 font-mono text-[10px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground sm:inline-flex"
            >
              <span>⌘K</span>
            </button>
          )}
        </div>
      </header>

      {/* Keep-Alive 4-Pane container */}
      <div
        data-workbench-panes-container=""
        className={cn("min-h-0 flex-1 overflow-hidden", gridClass)}
      >
        {WORKBENCH_PANE_IDS.map((pane) => {
          const isMounted = mountedPanes.includes(pane);
          if (!isMounted) return null;
          const isVisible = visiblePanes.includes(pane);
          const isFocused = focusedPane === pane;
          const meta = PANE_META[pane];
          return (
            <div
              key={pane}
              data-workbench-pane={pane}
              data-workbench-pane-visible={isVisible ? "true" : "false"}
              aria-hidden={!isVisible || undefined}
              onMouseDown={() => {
                if (isVisible && !isFocused) focusPane(pane);
              }}
              className={cn(
                "flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background",
                !isVisible && "hidden",
                isVisible && layout !== "single" && isFocused && "ring-1 ring-inset ring-primary/35",
              )}
            >
              {layout !== "single" && (
                <div className="flex shrink-0 items-center justify-between border-b border-border/60 bg-muted/25 px-2.5 py-1 text-[11px] font-medium text-muted-foreground">
                  <span className="inline-flex items-center gap-1.5">
                    <meta.icon className="h-3 w-3 text-primary" aria-hidden="true" />
                    <span>{tx(meta.zh, meta.en)}</span>
                  </span>
                  <button
                    type="button"
                    onClick={() => focusPane(pane)}
                    className="rounded px-1 text-[10px] hover:bg-accent hover:text-foreground"
                  >
                    {isFocused ? tx("当前焦点", "Focused") : tx("聚焦", "Focus")}
                  </button>
                </div>
              )}
              <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
                {renderPaneBody(pane)}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
