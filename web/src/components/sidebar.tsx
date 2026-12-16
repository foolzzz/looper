import { useCallback, useEffect, useRef, useState, type CSSProperties } from "react";
import {
  Bot,
  Layers,
  ChevronDown,
  Sliders,
  Sparkles,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
  Sun,
  Moon,
  Monitor,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { GlobalAttentionPill } from "@/components/global-attention-pill";
import { SignOut } from "@/components/sign-out";
import { SETTINGS_PAGES, type SettingsPageId } from "@/lib/settings-pages";
import { fetchOverview } from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
import { useThemePreference, type ThemePreference } from "@/lib/theme";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { cn } from "@/lib/utils";
import { workSelection, workSubFromHash } from "@/lib/work";

/** "history" is one agent's session, or every run of one role; "projects" is one project;
 * "settings" is one of the Settings pages, from the group at the bottom. */
export type Page = "dashboard" | "work" | "tasks" | "ledger" | "gates" | "projects" | "schedules" | "messages" | "intents" | "memory" | "settings" | "history";

export const WORK_FAMILY_PAGES = new Set<Page>(["work", "dashboard", "tasks", "ledger", "gates", "schedules", "messages", "memory", "intents"]);

export function isWorkFamilyPage(page: Page): boolean {
  return WORK_FAMILY_PAGES.has(page);
}

const NAV_ITEMS: { page: Page; icon: React.ElementType }[] = [
  { page: "work", icon: Layers },
];

interface SidebarProps {
  activePage: Page;
  /** The Settings page open in the current route, if any. */
  activeSettingsPage: SettingsPageId | null;
  /** Retained as optional for caller compatibility; projects now live inside Work. */
  activeProjectId?: string | null;
  onNavigate: (page: Page) => void;
  /** Retained as optional for caller compatibility; projects now live inside Work. */
  onOpenProject?: (projectId: string) => void;
  onOpenSettings: (page: SettingsPageId) => void;
  /** Optional trigger for the global Cmd+K command palette. */
  onOpenCommandPalette?: () => void;
  /** Below the lg breakpoint the sidebar is a drawer: shown only while open. */
  open: boolean;
  onClose: () => void;
  /** Hidden while another surface (e.g. Work conversation full screen) owns the whole viewport. */
  hidden?: boolean;
}

export const SIDEBAR_ID = "app-sidebar";
export const SIDEBAR_COLLAPSED_KEY = "looper.sidebar.collapsed";
export const SIDEBAR_WIDTH_KEY = "looper.sidebar.width";
export const SIDEBAR_MIN_WIDTH = 168;
export const SIDEBAR_MAX_WIDTH = 300;
export const SIDEBAR_DEFAULT_WIDTH = 224;
export const SIDEBAR_COLLAPSE_THRESHOLD = 112;
export const SIDEBAR_RAIL_WIDTH = 48;

function clampSidebarWidth(value: number): number {
  if (!Number.isFinite(value)) return SIDEBAR_DEFAULT_WIDTH;
  return Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, Math.round(value)));
}

function storedCollapsedPref(): boolean | null {
  try {
    const raw = window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY);
    if (raw === "true") return true;
    if (raw === "false") return false;
    return null;
  } catch {
    return null;
  }
}

function storedSidebarWidth(): number {
  try {
    const raw = window.localStorage.getItem(SIDEBAR_WIDTH_KEY);
    if (raw === null || raw.trim() === "") return SIDEBAR_DEFAULT_WIDTH;
    return clampSidebarWidth(Number(raw));
  } catch {
    return SIDEBAR_DEFAULT_WIDTH;
  }
}

function persistCollapsed(next: boolean): void {
  try {
    window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, String(next));
  } catch {
    // Without storage the sidebar still toggles for this session.
  }
}

function isEmployeeHubHash(): boolean {
  if (typeof window === "undefined") return false;
  const mapped = workSubFromHash(window.location.hash);
  if (!mapped) return false;
  const sel = workSelection(mapped);
  return sel?.kind === "view" && sel.page === "employee";
}

function persistWidth(width: number): void {
  try {
    window.localStorage.setItem(SIDEBAR_WIDTH_KEY, String(width));
  } catch {
    // Without storage the sidebar still resizes for this session.
  }
}

export function Sidebar({
  activePage,
  activeSettingsPage,
  onNavigate,
  onOpenSettings,
  onOpenCommandPalette,
  open,
  onClose,
  hidden = false,
}: SidebarProps) {
  const { explicitLocale, tx } = useWorkLocale();
  const [collapsedPref, setCollapsedPref] = useState<boolean | null>(storedCollapsedPref);
  const [sidebarWidth, setSidebarWidth] = useState<number>(storedSidebarWidth);
  const [dragging, setDragging] = useState(false);
  const dragRef = useRef<{ startX: number; startWidth: number; pointerId: number } | null>(null);

  const collapsed = collapsedPref !== null ? collapsedPref : isWorkFamilyPage(activePage);

  const applyCollapsed = useCallback((next: boolean) => {
    setCollapsedPref(next);
    persistCollapsed(next);
  }, []);

  const toggleCollapsed = useCallback(() => {
    applyCollapsed(!collapsed);
  }, [applyCollapsed, collapsed]);

  const applyWidth = useCallback((rawWidth: number) => {
    if (rawWidth < SIDEBAR_COLLAPSE_THRESHOLD) {
      applyCollapsed(true);
      return;
    }
    const clamped = clampSidebarWidth(rawWidth);
    setSidebarWidth(clamped);
    persistWidth(clamped);
    applyCollapsed(false);
  }, [applyCollapsed]);

  useEffect(() => {
    if (hidden) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented || !(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey) return;
      if (event.key.toLowerCase() !== "b") return;
      event.preventDefault();
      toggleCollapsed();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [hidden, toggleCollapsed]);

  const waitingGates = useWaitingGates();
  const [version, setVersion] = useState<string | null>(null);
  const [, setHashTick] = useState(0);
  useEffect(() => {
    const onHash = () => setHashTick((n) => n + 1);
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  useEffect(() => {
    let live = true;
    fetchOverview()
      .then((overview) => {
        if (live && overview.version) setVersion(overview.version);
      })
      .catch(() => {});
    return () => {
      live = false;
    };
  }, []);

  const workNavLabel = explicitLocale === "en" ? "Work" : explicitLocale === "zh" ? "工作台" : "Work 工作台";
  const employeeNavLabel = tx("数字员工", "Digital Employee");
  const employeeHubActive = activePage === "work" && isEmployeeHubHash();
  const cornerBadge = collapsed
    ? "lg:absolute lg:-right-0.5 lg:-top-0.5 lg:ml-0 lg:h-4 lg:min-w-4 lg:justify-center lg:px-1 lg:py-0 lg:text-[9px] lg:leading-none"
    : undefined;

  const isNavItemActive = (page: Page) =>
    page === "work" ? isWorkFamilyPage(activePage) && !employeeHubActive : activePage === page;

  const asideStyle: CSSProperties | undefined = !collapsed
    ? ({ "--sidebar-w": `${sidebarWidth}px` } as CSSProperties)
    : undefined;

  return (
    <>
      <aside
        id={SIDEBAR_ID}
        aria-label="Navigation"
        hidden={hidden || undefined}
        inert={hidden || undefined}
        data-collapsed={collapsed ? "true" : undefined}
        data-sidebar-width={collapsed ? String(SIDEBAR_RAIL_WIDTH) : String(sidebarWidth)}
        style={asideStyle}
        className={cn(
          // The whole column scrolls when it is taller than the screen (a phone on its side, Settings open).
          "fixed inset-y-0 left-0 z-40 flex h-dvh w-56 shrink-0 flex-col overflow-y-auto overscroll-contain border-r border-border bg-card shadow-xl",
          !dragging && "transition-[transform,visibility,width] duration-200 motion-reduce:transition-none",
          "lg:visible lg:relative lg:z-auto lg:translate-x-0 lg:border-r-0 lg:bg-[var(--surface-shell)] lg:shadow-none",
          open ? "visible translate-x-0" : "invisible -translate-x-full",
          collapsed ? "lg:w-12 lg:overflow-x-hidden" : "lg:w-[var(--sidebar-w,224px)]",
          hidden && "hidden lg:hidden",
        )}
      >
        <div
          className={cn(
            "flex h-12 shrink-0 items-center gap-2 border-b border-border/50 px-3 lg:border-b-0",
            collapsed && "lg:justify-center lg:px-0",
          )}
        >
          <Bot className={cn("h-5 w-5 shrink-0 text-primary", collapsed && "lg:hidden")} />
          <span className={cn("truncate text-base font-semibold tracking-tight", collapsed && "lg:hidden")}>Looper</span>
          {version && (
            <span title={version} className={cn("whitespace-nowrap text-[11px] text-muted-foreground", collapsed && "lg:hidden")}>
              v{version}
            </span>
          )}
          <span className={cn("flex-1", collapsed && "lg:hidden")} />
          <button
            type="button"
            data-sidebar-collapse=""
            onClick={toggleCollapsed}
            aria-label={collapsed ? tx("展开侧栏", "Expand sidebar") : tx("收起侧栏", "Collapse sidebar")}
            title={collapsed ? tx("展开侧栏 (⌘B)", "Expand sidebar (⌘B)") : tx("收起侧栏 (⌘B)", "Collapse sidebar (⌘B)")}
            aria-expanded={!collapsed}
            className="hidden lg:flex h-8 w-8 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            {collapsed ? <PanelLeftOpen className="h-4 w-4" aria-hidden="true" /> : <PanelLeftClose className="h-4 w-4" aria-hidden="true" />}
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label={tx("关闭导航", "Close navigation")}
            className="-mr-1 flex h-9 w-9 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring lg:hidden"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {onOpenCommandPalette && (
          <div className={cn("shrink-0 px-2 pt-1", collapsed && "lg:px-1.5")}>
            <button
              type="button"
              onClick={onOpenCommandPalette}
              aria-label={tx("打开命令面板", "Open command palette")}
              title={collapsed
                ? tx("搜索智能体、会话与任务 (⌘K)", "Search agents, sessions & tasks (⌘K)")
                : tx("搜索智能体、会话与任务", "Search agents, sessions & tasks")}
              className={cn(
                "flex w-full items-center gap-2 rounded-lg border border-border/70 bg-background/60 px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                collapsed && "lg:mx-auto lg:h-8 lg:w-8 lg:justify-center lg:border-transparent lg:bg-transparent lg:px-0 lg:py-0",
              )}
            >
              <Search className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span className={cn("min-w-0 flex-1 truncate text-left", collapsed && "lg:hidden")}>{tx("搜索 / 跳转…", "Search / Jump…")}</span>
              <kbd className={cn("shrink-0 rounded bg-muted/70 px-1 py-0.5 font-mono text-[10px]", collapsed && "lg:hidden")}>⌘K</kbd>
            </button>
          </div>
        )}

        <GlobalAttentionPill collapsed={collapsed} onJumpWork={() => onNavigate("work")} />

        <nav className={cn("shrink-0 space-y-0.5 px-2 py-2.5", collapsed && "lg:px-1.5")}>
          {NAV_ITEMS.map(({ page, icon: Icon }) => {
            const active = isNavItemActive(page);
            const label = workNavLabel;
            return (
              <button
                key={page}
                type="button"
                onClick={() => onNavigate(page)}
                title={collapsed ? label : undefined}
                aria-label={collapsed ? label : undefined}
                aria-current={active ? "page" : undefined}
                className={cn(
                  "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 pointer-coarse:py-3 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  collapsed && "relative lg:mx-auto lg:h-8 lg:w-8 lg:justify-center lg:px-0 lg:py-0",
                  active
                    ? cn("bg-primary/10 text-primary", collapsed && "lg:bg-accent lg:text-foreground")
                    : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                <span className={cn("min-w-0 truncate text-left", collapsed && "lg:hidden")}>{label}</span>
                {page === "work" && waitingGates !== null && waitingGates > 0 && (
                  <Badge
                    variant="warning"
                    aria-label={`${waitingGates} ${waitingGates === 1 ? "gate" : "gates"} waiting for you`}
                    className={cn("ml-auto tabular-nums", cornerBadge)}
                  >
                    {waitingGates > 99 ? "99+" : waitingGates}
                  </Badge>
                )}
              </button>
            );
          })}
          <button
            type="button"
            data-sidebar-employee-hub=""
            onClick={() => {
              window.location.hash = "#work/view/employee";
              onClose();
            }}
            title={collapsed ? employeeNavLabel : undefined}
            aria-label={collapsed ? employeeNavLabel : undefined}
            aria-current={employeeHubActive ? "page" : undefined}
            className={cn(
              "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 pointer-coarse:py-3 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              collapsed && "relative lg:mx-auto lg:h-8 lg:w-8 lg:justify-center lg:px-0 lg:py-0",
              employeeHubActive
                ? cn("bg-primary/10 text-primary", collapsed && "lg:bg-accent lg:text-foreground")
                : "text-muted-foreground hover:bg-accent hover:text-foreground",
            )}
          >
            <Sparkles className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span className={cn("min-w-0 truncate text-left", collapsed && "lg:hidden")}>{employeeNavLabel}</span>
          </button>
        </nav>

        <div className="flex-1" aria-hidden="true" />

        <SettingsGroup activePage={activeSettingsPage} onOpen={onOpenSettings} collapsed={collapsed} />

        <div className={cn("shrink-0 space-y-1.5 border-t border-border/60 px-2 py-2.5", collapsed && "lg:px-1.5")}>
          <LocaleSwitcher collapsed={collapsed} />
          <ThemeSwitcher collapsed={collapsed} />
          <SignOut collapsed={collapsed} />
          <p className={cn("px-2 text-[11px] text-muted-foreground/80", collapsed && "lg:hidden")}>
            {tx("Looper 智能体系统", "Looper Agent System")}
          </p>
        </div>
      </aside>

      {!hidden && (
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label={tx("调整导航栏宽度", "Resize sidebar")}
          aria-valuemin={SIDEBAR_MIN_WIDTH}
          aria-valuemax={SIDEBAR_MAX_WIDTH}
          aria-valuenow={collapsed ? SIDEBAR_RAIL_WIDTH : sidebarWidth}
          tabIndex={0}
          onPointerDown={(event) => {
            if (event.button !== 0) return;
            event.preventDefault();
            const startWidth = collapsed ? SIDEBAR_RAIL_WIDTH : sidebarWidth;
            dragRef.current = { startX: event.clientX, startWidth, pointerId: event.pointerId };
            setDragging(true);
            try {
              event.currentTarget.setPointerCapture?.(event.pointerId);
            } catch {
              // Handle still tracks pointermove when pointer capture is unavailable.
            }
          }}
          onPointerMove={(event) => {
            const start = dragRef.current;
            if (!start || event.pointerId !== start.pointerId) return;
            applyWidth(start.startWidth + (event.clientX - start.startX));
          }}
          onPointerUp={(event) => {
            if (dragRef.current?.pointerId === event.pointerId) {
              dragRef.current = null;
              setDragging(false);
            }
          }}
          onPointerCancel={() => {
            dragRef.current = null;
            setDragging(false);
          }}
          onKeyDown={(event) => {
            const current = collapsed ? SIDEBAR_MIN_WIDTH : sidebarWidth;
            if (event.key === "ArrowLeft") {
              event.preventDefault();
              if (collapsed) return;
              const next = current - 16;
              if (next < SIDEBAR_MIN_WIDTH) applyCollapsed(true);
              else applyWidth(next);
            } else if (event.key === "ArrowRight") {
              event.preventDefault();
              applyWidth(collapsed ? SIDEBAR_MIN_WIDTH : current + 16);
            } else if (event.key === "Home") {
              event.preventDefault();
              applyWidth(SIDEBAR_MIN_WIDTH);
            } else if (event.key === "End") {
              event.preventDefault();
              applyWidth(SIDEBAR_MAX_WIDTH);
            }
          }}
          className={cn(
            "hidden lg:block w-1 shrink-0 cursor-col-resize touch-none bg-transparent transition-colors hover:bg-primary/25 focus-visible:bg-primary/35 focus-visible:outline-none",
            dragging && "bg-primary/30",
          )}
        />
      )}
    </>
  );
}

function LocaleSwitcher({ collapsed }: { collapsed: boolean }) {
  const { locale, setLocale, tx } = useWorkLocale();
  const nextLocale = locale === "zh" ? "en" : "zh";

  if (collapsed) {
    return (
      <button
        type="button"
        data-locale-toggle=""
        onClick={() => setLocale(nextLocale)}
        aria-label={tx("当前语言：中文，点击切换至 English", "Language: English, click to switch to 中文")}
        title={tx("语言：中文（点击切换 EN）", "Language: EN (click for 中文)")}
        className="mx-auto flex h-8 w-8 items-center justify-center rounded-lg text-[11px] font-semibold text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        {locale === "zh" ? "中" : "EN"}
      </button>
    );
  }

  return (
    <div
      role="group"
      aria-label={tx("界面语言", "Interface language")}
      className="grid grid-cols-2 gap-0.5 rounded-lg bg-muted/60 p-0.5"
    >
      {([
        { value: "zh", label: "中文" },
        { value: "en", label: "EN" },
      ] as const).map(({ value, label }) => {
        const active = locale === value;
        return (
          <button
            key={value}
            type="button"
            data-locale-option={value}
            aria-pressed={active}
            onClick={() => setLocale(value)}
            className={cn(
              "flex h-7 items-center justify-center rounded-md text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              active
                ? "bg-background text-foreground shadow-[0_1px_2px_rgba(0,0,0,0.06)]"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {label}
          </button>
        );
      })}
    </div>
  );
}

const THEME_OPTIONS: { value: ThemePreference; zh: string; en: string; icon: React.ElementType }[] = [
  { value: "light", zh: "浅色", en: "Light", icon: Sun },
  { value: "dark", zh: "深色", en: "Dark", icon: Moon },
  { value: "system", zh: "自动", en: "Auto", icon: Monitor },
];

function ThemeSwitcher({ collapsed }: { collapsed: boolean }) {
  const { tx } = useWorkLocale();
  const { preference, setPreference } = useThemePreference();

  if (collapsed) {
    const idx = THEME_OPTIONS.findIndex((opt) => opt.value === preference);
    const current = THEME_OPTIONS[idx >= 0 ? idx : 1];
    const next = THEME_OPTIONS[(idx + 1) % THEME_OPTIONS.length];
    const currentLabel = tx(current.zh, current.en);
    const nextLabel = tx(next.zh, next.en);
    const Icon = current.icon;
    return (
      <button
        type="button"
        onClick={() => setPreference(next.value)}
        aria-label={tx(`外观主题：${currentLabel}，点击切换至${nextLabel}`, `Theme: ${currentLabel}, click to switch to ${nextLabel}`)}
        title={tx(`外观：${currentLabel}（点击切换）`, `Theme: ${currentLabel} (click to switch)`)}
        className="mx-auto flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <Icon className="h-4 w-4" aria-hidden="true" />
      </button>
    );
  }

  return (
    <div
      role="group"
      aria-label={tx("外观主题", "Appearance theme")}
      className="grid grid-cols-3 gap-0.5 rounded-lg bg-muted/60 p-0.5"
    >
      {THEME_OPTIONS.map(({ value, zh, en, icon: Icon }) => {
        const active = preference === value;
        const label = tx(zh, en);
        return (
          <button
            key={value}
            type="button"
            aria-pressed={active}
            onClick={() => setPreference(value)}
            className={cn(
              "flex h-7 items-center justify-center gap-1 rounded-md text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              active
                ? "bg-background text-foreground shadow-[0_1px_2px_rgba(0,0,0,0.06)]"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <Icon className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{label}</span>
          </button>
        );
      })}
    </div>
  );
}

const SETTINGS_OPEN_KEY = "looper.sidebar.settings-open";
const SETTINGS_LIST_ID = "sidebar-settings-pages";

function storedOpen(): boolean | null {
  try {
    const value = window.localStorage.getItem(SETTINGS_OPEN_KEY);
    return value === null ? null : value === "true";
  } catch {
    return null;
  }
}

/** The Settings pages, one item each, in a group that folds; it opens by itself on a Settings page. */
function SettingsGroup({
  activePage,
  onOpen,
  collapsed = false,
}: {
  activePage: SettingsPageId | null;
  onOpen: (page: SettingsPageId) => void;
  collapsed?: boolean;
}) {
  const { tx } = useWorkLocale();
  const settingsLabel = tx("设置", "Settings");
  const [expanded, setExpanded] = useState(() => storedOpen() ?? activePage !== null);
  const [shownFor, setShownFor] = useState(activePage);
  if (activePage !== shownFor) {
    setShownFor(activePage);
    if (activePage !== null) setExpanded(true);
  }
  const toggle = () => {
    const next = !expanded;
    setExpanded(next);
    try {
      window.localStorage.setItem(SETTINGS_OPEN_KEY, String(next));
    } catch {
      // A per-viewer convenience: without storage the group starts as the route says.
    }
  };

  return (
    <nav aria-label={settingsLabel} className={cn("shrink-0 border-t border-border/60 px-2 py-2", collapsed && "lg:px-1.5")}>
      <button
        type="button"
        onClick={toggle}
        aria-expanded={expanded}
        aria-controls={SETTINGS_LIST_ID}
        title={collapsed ? settingsLabel : undefined}
        aria-label={collapsed ? settingsLabel : undefined}
        className={cn(
          "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 pointer-coarse:py-3 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
          collapsed && "lg:mx-auto lg:h-8 lg:w-8 lg:justify-center lg:px-0 lg:py-0",
          activePage !== null && !expanded
            ? cn("bg-primary/10 text-primary", collapsed && "lg:bg-accent lg:text-foreground")
            : "text-muted-foreground hover:bg-accent hover:text-foreground",
        )}
      >
        <Sliders className="h-4 w-4 shrink-0" aria-hidden="true" />
        <span className={cn("flex-1 text-left", collapsed && "lg:hidden")}>{settingsLabel}</span>
        <ChevronDown
          aria-hidden="true"
          className={cn("h-3.5 w-3.5 transition-transform duration-150 motion-reduce:transition-none", !expanded && "-rotate-90", collapsed && "lg:hidden")}
        />
      </button>
      <ul id={SETTINGS_LIST_ID} hidden={!expanded} className="mt-0.5 space-y-0.5">
        {SETTINGS_PAGES.map(({ id, label, icon: Icon }) => {
          const active = id === activePage;
          return (
            <li key={id}>
              <button
                type="button"
                onClick={() => onOpen(id)}
                aria-current={active ? "page" : undefined}
                title={collapsed ? label : undefined}
                aria-label={collapsed ? label : undefined}
                className={cn(
                  "flex w-full items-center gap-2.5 rounded-md py-1.5 pointer-coarse:py-3 pl-8 pr-2.5 text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  collapsed && "lg:mx-auto lg:h-7 lg:w-8 lg:justify-center lg:px-0 lg:py-0",
                  active ? cn("bg-primary/10 text-primary", collapsed && "lg:bg-accent lg:text-foreground") : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span className={cn("truncate", collapsed && "lg:hidden")}>{label}</span>
              </button>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}
