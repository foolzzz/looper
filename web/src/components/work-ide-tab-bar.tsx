import { useState } from "react";
import { Columns2, ExternalLink, FolderOpen, LayoutGrid, Loader2, Plus, Square, X } from "lucide-react";
import { useDesktopLocalOpener } from "@/lib/desktop-bridge";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { WorkspaceLayoutMode, WorkspaceTabItem } from "@/lib/workspace-tabs-store";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function tabStatusDotClass(tab: WorkspaceTabItem): string {
  if (tab.runtimeState === "working") {
    return "text-primary";
  }
  if (tab.runtimeState === "needs_you") {
    return "bg-warning";
  }
  if (tab.unread) {
    return "bg-primary";
  }
  return "bg-muted-foreground/40";
}

function tabStatusLabel(tab: WorkspaceTabItem, tx: (zh: string, en: string) => string): string {
  if (tab.runtimeState === "working") return tx("运行中", "Running");
  if (tab.runtimeState === "needs_you") return tx("待确认", "Needs attention");
  if (tab.unread) return tx("未读更新", "Unread update");
  return tx("空闲", "Idle");
}

interface DesktopPopoutBridge {
  openPopout?: (payload: {
    key: string;
    routeHash: string;
    title?: string;
  }) => Promise<{ ok: boolean; error?: string }>;
  popOutWindow?: (options?: {
    hash?: string;
    title?: string;
  }) => Promise<{ ok: boolean; error?: string }>;
}

function isAlreadyPopoutWindow(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.location.hash.includes("popout=1") || window.opener != null;
  } catch {
    return false;
  }
}

export function WorkIdeTabBar({
  tabs,
  activeTabId,
  visiblePaneIds,
  layout,
  activeWorkDir,
  creatingTab = false,
  onSelectTab,
  onCloseTab,
  onNewTab,
  onChangeLayout,
  onPopoutTab,
}: {
  tabs: WorkspaceTabItem[];
  activeTabId: string | null;
  visiblePaneIds: string[];
  layout: WorkspaceLayoutMode;
  activeWorkDir?: string | null;
  creatingTab?: boolean;
  onSelectTab: (tab: WorkspaceTabItem, options?: { openInSidePane?: boolean }) => void;
  onCloseTab: (tabId: string) => void;
  onNewTab: () => void;
  onChangeLayout: (layout: WorkspaceLayoutMode) => void;
  onPopoutTab?: (tab: WorkspaceTabItem) => void;
}) {
  const { tx } = useWorkLocale();
  const desktopOpener = useDesktopLocalOpener();
  const [openingIde, setOpeningIde] = useState(false);
  const [ideError, setIdeError] = useState<string | null>(null);
  const inPopout = isAlreadyPopoutWindow();

  const activeTab = tabs.find((t) => t.id === activeTabId) ?? tabs[0] ?? null;
  const effectiveWorkDir = activeWorkDir || activeTab?.workDir || null;
  const preferredIdeApp =
    desktopOpener?.apps.find((a) => a.id === "cursor")
    ?? desktopOpener?.apps.find((a) => a.id === "vscode")
    ?? desktopOpener?.apps[0]
    ?? null;

  const handleOpenInIde = async () => {
    if (!desktopOpener || !effectiveWorkDir || openingIde) return;
    setOpeningIde(true);
    setIdeError(null);
    try {
      const res = await desktopOpener.openPath(effectiveWorkDir, preferredIdeApp?.id);
      if (res && res.ok === false) {
        setIdeError(res.error || tx("无法打开本地目录", "Failed to open local worktree"));
      }
    } catch (err) {
      setIdeError(err instanceof Error ? err.message : tx("无法打开本地目录", "Failed to open local worktree"));
    } finally {
      setOpeningIde(false);
    }
  };

  const handlePopout = () => {
    if (!activeTab) return;
    if (onPopoutTab) {
      onPopoutTab(activeTab);
      return;
    }
    const routeHash = `#work/${activeTab.sub}`;
    const bridge = (typeof window !== "undefined" ? window.looperDesktop : undefined) as
      | DesktopPopoutBridge
      | undefined;
    if (bridge?.openPopout) {
      void bridge.openPopout({
        key: `ws:${activeTab.id}`,
        routeHash,
        title: activeTab.title,
      });
      return;
    }
    if (bridge?.popOutWindow) {
      void bridge.popOutWindow({ hash: routeHash, title: activeTab.title });
      return;
    }
    window.open(routeHash, "_blank", "noopener,noreferrer");
  };

  const layouts: Array<{
    id: WorkspaceLayoutMode;
    label: string;
    icon: typeof Square;
  }> = [
    { id: "single", label: tx("单窗", "Single"), icon: Square },
    { id: "split-2", label: tx("双栏并排", "Split 2"), icon: Columns2 },
    { id: "grid-4", label: tx("四宫格", "Grid 4"), icon: LayoutGrid },
  ];

  const canSplit = tabs.length >= 2;

  return (
    <div
      data-work-ide-tabbar=""
      className="flex min-h-9 shrink-0 flex-col border-b border-border/70 bg-muted/25"
    >
      <div className="flex min-h-9 items-center justify-between gap-1.5 px-2 py-0.5 pointer-coarse:min-h-12">
      <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        <div
          role="tablist"
          aria-label={tx("打开的工作区标签页", "Open workspace tabs")}
          className="flex min-w-0 items-center gap-1"
        >
          {tabs.map((tab) => {
            const isActive = tab.id === activeTabId;
            const isVisibleInGrid = !isActive && visiblePaneIds.includes(tab.id);
            const hasClose = tabs.length > 1;
            const statusText = tabStatusLabel(tab, tx);
            const fullTooltip = [
              tab.title,
              tab.botName ? `@${tab.botName}` : null,
              statusText,
              tx("Shift+点击并排分屏", "Shift+Click for split pane"),
            ]
              .filter(Boolean)
              .join(" · ");

            return (
              <div
                key={tab.id}
                data-ide-tab={tab.id}
                data-ide-tab-active={isActive ? "true" : undefined}
                data-ide-tab-visible={isVisibleInGrid ? "true" : undefined}
                className={cn(
                  "group flex max-w-[13rem] shrink-0 items-center rounded-md border text-xs transition-colors",
                  isActive
                    ? "border-border/90 bg-background text-foreground shadow-xs"
                    : isVisibleInGrid
                      ? "border-primary/30 bg-primary/5 text-foreground/90 hover:bg-accent/60"
                      : "border-transparent bg-transparent text-muted-foreground hover:bg-accent/55 hover:text-foreground",
                )}
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  title={fullTooltip}
                  onClick={(e) => onSelectTab(tab, { openInSidePane: e.shiftKey })}
                  className={cn(
                    "flex min-w-0 items-center gap-1.5 py-1 text-left pointer-coarse:min-h-11",
                    hasClose ? "rounded-l-md pl-2 pr-1" : "rounded-md px-2",
                    FOCUS,
                  )}
                >
                  {tab.runtimeState === "working" ? (
                    <Loader2
                      aria-hidden="true"
                      data-ide-tab-dot="working"
                      className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary"
                    />
                  ) : (
                    <span
                      aria-hidden="true"
                      data-ide-tab-dot={tab.runtimeState ?? (tab.unread ? "unread" : "idle")}
                      className={cn("h-1.5 w-1.5 shrink-0 rounded-full", tabStatusDotClass(tab))}
                    />
                  )}
                  <span className="max-w-[9rem] truncate font-medium">{tab.title}</span>
                </button>
                {hasClose && (
                  <button
                    type="button"
                    data-ide-tab-close={tab.id}
                    aria-label={tx(`关闭标签 ${tab.title}`, `Close tab ${tab.title}`)}
                    title={tx("关闭标签", "Close tab")}
                    onClick={(e) => {
                      e.stopPropagation();
                      onCloseTab(tab.id);
                    }}
                    className={cn(
                      "flex h-5 w-5 shrink-0 items-center justify-center rounded-r-md text-muted-foreground/75 transition-colors hover:bg-accent hover:text-foreground pointer-coarse:min-h-11 pointer-coarse:min-w-11",
                      FOCUS,
                    )}
                  >
                    <X className="h-3 w-3" aria-hidden="true" />
                  </button>
                )}
              </div>
            );
          })}
        </div>

        <button
          type="button"
          data-ide-new-tab=""
          disabled={creatingTab}
          aria-label={tx("新建工作区标签页", "New workspace tab")}
          title={tx("新建工作区标签页 (⌥T)", "New workspace tab (⌥T)")}
          onClick={onNewTab}
          className={cn(
            "flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 pointer-coarse:min-h-11 pointer-coarse:min-w-11",
            FOCUS,
          )}
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>

      <div className="flex shrink-0 items-center gap-1">
        <div
          data-ide-layout-switcher=""
          role="group"
          aria-label={tx("工作区布局模式", "Workspace layout mode")}
          className="hidden items-center rounded-md border border-border/70 bg-background/70 p-0.5 lg:inline-flex"
        >
          {layouts.map((item) => {
            const Icon = item.icon;
            const disabled = item.id !== "single" && !canSplit;
            const active = layout === item.id && !disabled;
            const btnTitle = disabled
              ? tx("至少打开 2 个标签页后可分屏", "Open 2+ tabs to split")
              : item.label;
            return (
              <button
                key={item.id}
                type="button"
                data-ide-layout={item.id}
                disabled={disabled}
                aria-pressed={active}
                aria-label={item.label}
                title={btnTitle}
                onClick={() => onChangeLayout(item.id)}
                className={cn(
                  "inline-flex h-6 items-center gap-1 rounded px-1.5 text-[11px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 pointer-coarse:min-h-11 pointer-coarse:px-2.5",
                  FOCUS,
                  active
                    ? "bg-primary/12 text-primary"
                    : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span className="hidden md:inline">{item.label}</span>
              </button>
            );
          })}
        </div>

        {desktopOpener && effectiveWorkDir && (
          <button
            type="button"
            data-ide-open-worktree=""
            disabled={openingIde}
            onClick={() => void handleOpenInIde()}
            aria-label={tx(
              `在 ${preferredIdeApp?.label ?? "IDE"} 中打开目录`,
              `Open worktree in ${preferredIdeApp?.label ?? "IDE"}`,
            )}
            title={tx(
              `在 ${preferredIdeApp?.label ?? "IDE"} 中打开 ${effectiveWorkDir}`,
              `Open ${effectiveWorkDir} in ${preferredIdeApp?.label ?? "IDE"}`,
            )}
            className={cn(
              "inline-flex h-6 items-center gap-1 rounded-md border border-border/70 bg-background/70 px-2 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:opacity-45 pointer-coarse:min-h-11",
              FOCUS,
            )}
          >
            <FolderOpen className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span className="hidden lg:inline">
              {preferredIdeApp?.label ?? tx("打开 IDE", "IDE")}
            </span>
          </button>
        )}

        {activeTab && !inPopout && (
          <button
            type="button"
            data-ide-popout=""
            onClick={handlePopout}
            aria-label={tx("在独立窗口打开", "Pop out workspace window")}
            title={tx("在独立窗口打开", "Pop out workspace window")}
            className={cn(
              "inline-flex h-6 w-6 items-center justify-center rounded-md border border-border/70 bg-background/70 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground pointer-coarse:min-h-11 pointer-coarse:min-w-11",
              FOCUS,
            )}
          >
            <ExternalLink className="h-3 w-3" aria-hidden="true" />
          </button>
        )}
      </div>
      </div>
      {ideError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 border-t border-destructive/30 bg-destructive/10 px-2.5 py-1 text-[11px] text-destructive"
        >
          <span className="min-w-0 truncate">{ideError}</span>
          <button
            type="button"
            aria-label={tx("关闭错误", "Dismiss error")}
            onClick={() => setIdeError(null)}
            className={cn(
              "flex h-5 w-5 shrink-0 items-center justify-center rounded hover:bg-destructive/15 pointer-coarse:min-h-11 pointer-coarse:min-w-11",
              FOCUS,
            )}
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}
    </div>
  );
}
