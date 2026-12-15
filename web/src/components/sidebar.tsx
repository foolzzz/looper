import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import {
  LayoutDashboard,
  ListTodo,
  BookOpen,
  MessageCircleQuestion,
  Bot,
  CalendarClock,
  Radio,
  Layers,
  ListChecks,
  BrainCircuit,
  ChevronDown,
  Sliders,
  Folder,
  Loader2,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Search,
  Sun,
  Moon,
  Monitor,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { SandboxExemptBadge } from "@/components/sandbox-exempt-badge";
import { GlobalAttentionPill } from "@/components/global-attention-pill";
import { SignOut } from "@/components/sign-out";
import { ProjectDialog } from "@/components/project-dialog";
import { SETTINGS_PAGES, type SettingsPageId } from "@/lib/settings-pages";
import { fetchOverview } from "@/lib/api";
import { intentsSettingsGet } from "@/lib/api-leads";
import { useThemePreference, type ThemePreference } from "@/lib/theme";
import { useProjects } from "@/lib/use-projects";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { useLedger } from "@/lib/use-ledger";
import { cn } from "@/lib/utils";

/** "history" is one agent's session, or every run of one role; "projects" is one project, from the
 * sidebar's project list; "settings" is one of the Settings pages, from the group at the bottom. */
export type Page = "dashboard" | "work" | "tasks" | "ledger" | "gates" | "projects" | "schedules" | "messages" | "intents" | "memory" | "settings" | "history";

const NAV_ITEMS: { page: Page; label: string; icon: React.ElementType }[] = [
  { page: "dashboard", label: "Dashboard", icon: LayoutDashboard },
  { page: "work", label: "Work 工作台", icon: Layers },
  { page: "tasks", label: "Tasks", icon: ListTodo },
  { page: "gates", label: "User Gates", icon: MessageCircleQuestion },
  { page: "schedules", label: "Schedules", icon: CalendarClock },
  { page: "messages", label: "Message stream", icon: Radio },
  { page: "memory", label: "Memory 记忆", icon: BrainCircuit },
];

interface SidebarProps {
  activePage: Page;
  /** The Settings page open in the current route, if any. */
  activeSettingsPage: SettingsPageId | null;
  /** The project open in the current route (its page, or the Tasks list filtered by it), if any. */
  activeProjectId: string | null;
  onNavigate: (page: Page) => void;
  onOpenProject: (projectId: string) => void;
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
const COLLAPSED_KEY = "looper.sidebar.collapsed";

function storedCollapsed(): boolean {
  try {
    return window.localStorage.getItem(COLLAPSED_KEY) === "true";
  } catch {
    return false;
  }
}

export function Sidebar({
  activePage,
  activeSettingsPage,
  activeProjectId,
  onNavigate,
  onOpenProject,
  onOpenSettings,
  onOpenCommandPalette,
  open,
  onClose,
  hidden = false,
}: SidebarProps) {
  const [collapsed, setCollapsed] = useState(storedCollapsed);
  const toggleCollapsed = () => {
    setCollapsed((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(COLLAPSED_KEY, String(next));
      } catch {
        // Without storage the sidebar still toggles for this session.
      }
      return next;
    });
  };
  const waitingGates = useWaitingGates();
  const ledger = useLedger();
  const [version, setVersion] = useState<string | null>(null);
  const [intentsOn, setIntentsOn] = useState(false);
  useEffect(() => {
    let live = true;
    intentsSettingsGet().then(
      (settings) => { if (live) setIntentsOn(settings.enabled === true); },
      () => { if (live) setIntentsOn(false); },
    );
    return () => { live = false; };
  }, []);
  const navItems = [
    ...NAV_ITEMS.slice(0, 3),
    ...(ledger.enabled ? [{ page: "ledger" as const, label: "Ledger 账本", icon: BookOpen }] : []),
    ...NAV_ITEMS.slice(3),
    ...(intentsOn ? [{ page: "intents" as const, label: "Intents 意图", icon: ListChecks }] : []),
  ];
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

  const cornerBadge = collapsed
    ? "lg:absolute lg:right-0.5 lg:top-0.5 lg:ml-0 lg:h-4 lg:min-w-4 lg:justify-center lg:px-1 lg:py-0 lg:text-[10px] lg:leading-none"
    : undefined;
  const cornerUnknown = collapsed
    ? "lg:absolute lg:right-1 lg:top-0.5 lg:ml-0 lg:text-[10px] lg:leading-tight"
    : undefined;

  return (
    <aside
      id={SIDEBAR_ID}
      aria-label="Navigation"
      hidden={hidden || undefined}
      inert={hidden || undefined}
      data-collapsed={collapsed ? "true" : undefined}
      className={cn(
        // The whole column scrolls when it is taller than the screen (a phone on its side, Settings open).
        "fixed inset-y-0 left-0 z-40 flex h-dvh w-56 flex-col overflow-y-auto overscroll-contain border-r border-border bg-card shadow-xl",
        "transition-[transform,visibility,width] duration-200 motion-reduce:transition-none",
        "lg:visible lg:static lg:z-auto lg:translate-x-0 lg:border-r-0 lg:bg-[var(--surface-shell)] lg:shadow-none",
        open ? "visible translate-x-0" : "invisible -translate-x-full",
        collapsed && "lg:w-16 lg:overflow-x-hidden",
        hidden && "hidden lg:hidden",
      )}
    >
      <div className={cn("flex h-13 shrink-0 items-center gap-2 px-4 border-b border-border/50 lg:border-b-0", collapsed && "lg:justify-center lg:px-2")}>
        <Bot className={cn("h-6 w-6 text-primary", collapsed && "lg:hidden")} />
        <span className={cn("text-lg font-semibold tracking-tight", collapsed && "lg:hidden")}>Looper</span>
        {version && (
          <span title={version} className={cn("whitespace-nowrap text-xs text-muted-foreground", collapsed && "lg:hidden")}>
            v{version}
          </span>
        )}
        <span className={cn("flex-1", collapsed && "lg:hidden")} />
        <button
          type="button"
          data-sidebar-collapse=""
          onClick={toggleCollapsed}
          aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!collapsed}
          className="hidden lg:flex h-8 w-8 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          {collapsed ? <PanelLeftOpen className="h-4 w-4" aria-hidden="true" /> : <PanelLeftClose className="h-4 w-4" aria-hidden="true" />}
        </button>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close navigation"
          className="-mr-2 flex h-9 w-9 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring lg:hidden"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      {onOpenCommandPalette && (
        <div className={cn("shrink-0 px-2 pt-2", collapsed && "lg:px-2")}>
          <button
            type="button"
            onClick={onOpenCommandPalette}
            aria-label="打开命令面板"
            title={collapsed ? "搜索智能体、会话与任务 (⌘K)" : "搜索智能体、会话与任务"}
            className={cn(
              "flex w-full items-center gap-2 rounded-lg border border-border/70 bg-background/60 px-2.5 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
              collapsed && "lg:justify-center lg:px-0 lg:py-2",
            )}
          >
            <Search className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className={cn("min-w-0 flex-1 truncate text-left", collapsed && "lg:hidden")}>搜索 / 跳转…</span>
            <kbd className={cn("shrink-0 rounded bg-muted/70 px-1 py-0.5 font-mono text-[10px]", collapsed && "lg:hidden")}>⌘K</kbd>
          </button>
        </div>
      )}

      <GlobalAttentionPill collapsed={collapsed} onJumpWork={() => onNavigate("work")} />

      <nav className="shrink-0 px-2 py-3 space-y-0.5">
        {navItems.map(({ page, label, icon: Icon }) => {
          const badgeNote = page === "ledger"
            ? (ledger.count === null ? "待处理数量未知" : ledger.count > 0 ? `${ledger.count} 项待你处理` : "")
            : page === "gates" && waitingGates !== null && waitingGates > 0
              ? `${waitingGates} ${waitingGates === 1 ? "gate" : "gates"} waiting for you`
              : "";
          return (
            <button
              key={page}
              type="button"
              onClick={() => onNavigate(page)}
              title={collapsed ? label : undefined}
              aria-label={collapsed ? (badgeNote ? `${label}, ${badgeNote}` : label) : undefined}
              aria-current={collapsed && activePage === page ? "page" : undefined}
              className={cn(
                "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 pointer-coarse:py-3 text-[13px] font-medium transition-colors",
                page === "work" && "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                collapsed && "relative lg:justify-center lg:px-0 lg:py-2.5 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                activePage === page
                  ? cn("bg-primary/10 text-primary", collapsed && "lg:ring-1 lg:ring-primary/30")
                  : "text-muted-foreground hover:bg-accent hover:text-foreground"
              )}
            >
              <Icon className="h-4 w-4" />
              <span className={cn("min-w-0 text-left", collapsed && "lg:hidden")}>{label}
                {page === "ledger" && ledger.stale && <span className="block text-xs">暂无法刷新</span>}
              </span>
              {page === "ledger" && ledger.count === null && (
                <span className={cn("ml-auto", cornerUnknown)} aria-label="待处理数量未知">?</span>
              )}
              {page === "ledger" && ledger.count !== null && ledger.count > 0 && (
                <Badge variant="warning" aria-label={`${ledger.count} 项待你处理`} className={cn("ml-auto tabular-nums", cornerBadge)}>
                  {ledger.count > 99 ? "99+" : ledger.count}
                </Badge>
              )}
              {page === "gates" && waitingGates !== null && waitingGates > 0 && (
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
      </nav>

      <ProjectsSection activeProjectId={activeProjectId} onOpenProject={onOpenProject} collapsed={collapsed} />

      <SettingsGroup activePage={activeSettingsPage} onOpen={onOpenSettings} collapsed={collapsed} />

      <div className="shrink-0 space-y-1.5 border-t border-border/60 px-2 py-2.5">
        <ThemeSwitcher collapsed={collapsed} />
        <SignOut collapsed={collapsed} />
        <p className={cn("px-2 text-[11px] text-muted-foreground/80", collapsed && "lg:hidden")}>Looper Agent System</p>
      </div>
    </aside>
  );
}

const THEME_OPTIONS: { value: ThemePreference; label: string; icon: React.ElementType }[] = [
  { value: "light", label: "浅色", icon: Sun },
  { value: "dark", label: "深色", icon: Moon },
  { value: "system", label: "自动", icon: Monitor },
];

function ThemeSwitcher({ collapsed }: { collapsed: boolean }) {
  const { preference, setPreference } = useThemePreference();

  if (collapsed) {
    const idx = THEME_OPTIONS.findIndex((opt) => opt.value === preference);
    const current = THEME_OPTIONS[idx >= 0 ? idx : 1];
    const next = THEME_OPTIONS[(idx + 1) % THEME_OPTIONS.length];
    const Icon = current.icon;
    return (
      <button
        type="button"
        onClick={() => setPreference(next.value)}
        aria-label={`外观主题：${current.label}，点击切换至${next.label}`}
        title={`外观：${current.label}（点击切换）`}
        className="flex h-8 w-full items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <Icon className="h-4 w-4" aria-hidden="true" />
      </button>
    );
  }

  return (
    <div
      role="group"
      aria-label="外观主题"
      className="grid grid-cols-3 gap-0.5 rounded-lg bg-muted/60 p-0.5"
    >
      {THEME_OPTIONS.map(({ value, label, icon: Icon }) => {
        const active = preference === value;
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
  const [expanded, setExpanded] = useState(() => storedOpen() ?? activePage !== null);
  // Opening a Settings page (from a link too) opens the group, so the page's item shows.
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
    <nav aria-label="Settings" className="shrink-0 border-t border-border px-2 py-2">
      <button
        type="button"
        onClick={toggle}
        aria-expanded={expanded}
        aria-controls={SETTINGS_LIST_ID}
        title={collapsed ? "Settings" : undefined}
        aria-label={collapsed ? "Settings" : undefined}
        className={cn(
          "flex w-full items-center gap-3 rounded-md px-3 py-2 pointer-coarse:py-3 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
          collapsed && "lg:justify-center lg:px-0 lg:py-2.5",
          activePage !== null && !expanded
            ? cn("bg-primary/10 text-primary", collapsed && "lg:ring-1 lg:ring-primary/30")
            : "text-muted-foreground hover:bg-accent hover:text-foreground",
        )}
      >
        <Sliders className="h-4 w-4" />
        <span className={cn("flex-1 text-left", collapsed && "lg:hidden")}>Settings</span>
        <ChevronDown
          aria-hidden="true"
          className={cn("h-4 w-4 transition-transform duration-150 motion-reduce:transition-none", !expanded && "-rotate-90", collapsed && "lg:hidden")}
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
                  "flex w-full items-center gap-2.5 rounded-md py-1.5 pointer-coarse:py-3 pl-9 pr-3 text-sm transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  collapsed && "lg:justify-center lg:px-0 lg:py-2",
                  active ? cn("bg-primary/10 text-primary", collapsed && "lg:ring-1 lg:ring-primary/30") : "text-muted-foreground hover:bg-accent hover:text-foreground",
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

function ProjectsSection({
  activeProjectId,
  onOpenProject,
  collapsed = false,
}: {
  activeProjectId: string | null;
  onOpenProject: (projectId: string) => void;
  collapsed?: boolean;
}) {
  const { projects, projectsRoot, error } = useProjects();
  const [creating, setCreating] = useState(false);

  return (
    // Below lg the list grows with its projects and the drawer scrolls; from lg up it scrolls on its own, and keeps
    // a few rows when the window is short.
    <section aria-label="Projects" className="flex flex-1 flex-col border-t border-border lg:min-h-32">
      <div className={cn("flex shrink-0 items-center justify-between pl-5 pr-3 pt-3 pb-1", collapsed && "lg:justify-center lg:px-0 lg:py-2")}>
        <span className={cn("font-mono text-xs font-medium uppercase tracking-wider text-muted-foreground", collapsed && "lg:hidden")}>
          Projects
        </span>
        <button
          type="button"
          onClick={() => setCreating(true)}
          aria-label="New project"
          title="New project"
          className="flex h-6 w-6 pointer-coarse:-my-2.5 pointer-coarse:-mr-2.5 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <Plus className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="space-y-0.5 px-2 pb-3 lg:min-h-0 lg:flex-1 lg:overflow-y-auto lg:overscroll-contain">
        {projects === null ? (
          error && <p className={cn("px-3 py-1.5 text-xs text-destructive", collapsed && "lg:hidden")}>{error}</p>
        ) : projects.length === 0 ? (
          <p className={cn("px-3 py-1.5 text-xs text-muted-foreground", collapsed && "lg:hidden")}>No projects yet</p>
        ) : (
          projects.map((p) => {
            const active = p.project_id === activeProjectId;
            return (
              <button
                key={p.project_id}
                type="button"
                onClick={() => onOpenProject(p.project_id)}
                aria-current={active ? "page" : undefined}
                aria-label={collapsed ? p.name : undefined}
                title={`${p.name}${p.work_dir ? ` — ${p.work_dir}` : ""}\n${p.task_count} ${p.task_count === 1 ? "task" : "tasks"}, ${p.active_count} active`}
                className={cn(
                  "flex w-full items-center gap-2 rounded-md px-3 py-1.5 pointer-coarse:py-3 text-sm transition-colors",
                  collapsed && "relative lg:justify-center lg:px-0 lg:py-2 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  active
                    ? cn("bg-primary/10 text-primary", collapsed && "lg:ring-1 lg:ring-primary/30")
                    : "text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <Folder className="h-4 w-4 shrink-0" />
                <span className={cn("min-w-0 flex-1 truncate text-left", collapsed && "lg:hidden")}>{p.name}</span>
                <SandboxExemptBadge project={p} className={cn("shrink-0", collapsed && "lg:hidden")} />
                {p.active_count > 0 ? (
                  <span className={cn("flex shrink-0 items-center gap-1 text-xs tabular-nums text-primary", collapsed && "lg:absolute lg:right-0.5 lg:top-0.5 lg:gap-0 lg:rounded-full lg:bg-primary/15 lg:px-1 lg:text-[10px] lg:leading-tight")}>
                    <Loader2 className={cn("h-3 w-3 motion-safe:animate-spin", collapsed && "lg:hidden")} />
                    {p.active_count}
                    <span className="sr-only"> active</span>
                  </span>
                ) : (
                  <span className={cn("shrink-0 text-xs tabular-nums text-muted-foreground", collapsed && "lg:hidden")}>
                    {p.task_count}
                    <span className="sr-only">{p.task_count === 1 ? " task" : " tasks"}</span>
                  </span>
                )}
              </button>
            );
          })
        )}
      </div>

      {/* On document.body: the sidebar's translate would otherwise confine the fixed dialog to the sidebar. */}
      {creating && createPortal(
        <ProjectDialog
          projectsRoot={projectsRoot}
          onClose={() => setCreating(false)}
          onCreated={(project) => {
            setCreating(false);
            onOpenProject(project.project_id);
          }}
        />,
        document.body,
      )}
    </section>
  );
}
