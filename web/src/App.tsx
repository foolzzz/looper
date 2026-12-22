import { Component, Suspense, lazy, useCallback, useEffect, useState, type ReactNode } from "react";
import { BookOpen, BrainCircuit, CalendarClock, LayoutDashboard, ListChecks, ListTodo, Loader2, Menu, MessageSquare, Radio, ShieldAlert } from "lucide-react";
import { cn } from "@/lib/utils";
import { useWorkLocale } from "@/lib/i18n";
import { useThemePreference } from "@/lib/theme";
import { Sidebar, SIDEBAR_ID, type Page } from "@/components/sidebar";
import { Badge } from "@/components/ui/badge";
import { CommandPalette } from "@/components/command-palette";
import { ClaudeCheckBanner } from "@/components/claude-check-banner";
import { DrainBanner } from "@/components/drain-banner";
import { DegradedBanner } from "@/components/degraded-banner";
import { SessionEndedBanner } from "@/components/session-ended-banner";
import { WorkStatusBar } from "@/components/work-status-bar";
import { intentsSettingsGet } from "@/lib/api-leads";
import { fetchIncidentSummary, INCIDENTS_CHANGED_EVENT, type IncidentSummary } from "@/lib/api-incidents";
import { useSessionEnded } from "@/lib/session";
import { startRealtimeTopic } from "@/lib/polling";
import { WaitingGatesProvider } from "@/lib/use-waiting-gates";
import { LedgerProvider, useLedger } from "@/lib/use-ledger";
import { historyHref, isHistoryRole } from "@/lib/history-routes";
import { workProjectSub, workSelection, workSubFromHash, workViewSub } from "@/lib/work";
import { DEFAULT_SETTINGS_PAGE, isSettingsPage, type SettingsPageId } from "@/lib/settings-pages";

const DashboardPage = lazy(() => import("@/pages/dashboard").then((m) => ({ default: m.DashboardPage })));
const TasksPage = lazy(() => import("@/pages/tasks").then((m) => ({ default: m.TasksPage })));
const GatesPage = lazy(() => import("@/pages/gates").then((m) => ({ default: m.GatesPage })));
const SchedulesPage = lazy(() => import("@/pages/schedules").then((m) => ({ default: m.SchedulesPage })));
const MessageStreamPage = lazy(() => import("@/pages/message-stream").then((m) => ({ default: m.MessageStreamPage })));
const IntentsPage = lazy(() => import("@/pages/intents").then((m) => ({ default: m.IntentsPage })));
const MemoryPage = lazy(() => import("@/pages/memory").then((m) => ({ default: m.MemoryPage })));
const LedgerPage = lazy(() => import("@/pages/ledger").then((m) => ({ default: m.LedgerPage })));
const SettingsPage = lazy(() => import("@/pages/settings").then((m) => ({ default: m.SettingsPage })));
const DigitalEmployeeHubPage = lazy(() => import("@/pages/digital-employee-hub").then((m) => ({ default: m.DigitalEmployeeHubPage })));
const AgentHistoryPage = lazy(() => import("@/pages/agent-history").then((m) => ({ default: m.AgentHistoryPage })));
const ProjectPage = lazy(() => import("@/pages/project").then((m) => ({ default: m.ProjectPage })));
const WorkPage = lazy(() => import("@/pages/work").then((m) => ({ default: m.WorkPage })));

function PageLoadingFallback() {
  const { tx } = useWorkLocale();
  return (
    <div
      role="status"
      aria-live="polite"
      data-page-loading=""
      className="flex h-full w-full items-center justify-center gap-2 text-xs text-muted-foreground"
    >
      <Loader2 className="h-4 w-4 motion-safe:animate-spin" aria-hidden="true" />
      <span>{tx("加载视图中…", "Loading view…")}</span>
    </div>
  );
}

interface RouteErrorBoundaryProps {
  resetKey: string;
  title: string;
  detail: string;
  reloadLabel: string;
  onReload?: () => void;
  children: ReactNode;
}

interface RouteErrorBoundaryState {
  hasError: boolean;
}

export class RouteErrorBoundary extends Component<RouteErrorBoundaryProps, RouteErrorBoundaryState> {
  override state: RouteErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(): RouteErrorBoundaryState {
    return { hasError: true };
  }

  override componentDidUpdate(prevProps: RouteErrorBoundaryProps) {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false });
    }
  }

  override render() {
    if (this.state.hasError) {
      const handleReload = this.props.onReload ?? (() => window.location.reload());
      return (
        <div className="flex h-full w-full items-center justify-center p-6">
          <div
            role="alert"
            className="flex max-w-md flex-col items-center gap-3 rounded-xl border border-border bg-card p-6 text-center shadow-sm"
          >
            <p className="text-sm font-medium text-foreground">{this.props.title}</p>
            <p className="text-xs leading-relaxed text-muted-foreground">{this.props.detail}</p>
            <button
              type="button"
              onClick={handleReload}
              className="mt-1 inline-flex h-8 items-center justify-center rounded-md border border-border bg-background px-3 text-xs font-medium text-foreground transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              {this.props.reloadLabel}
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

const PAGES = new Set<Page>(["dashboard", "work", "employee", "tasks", "ledger", "gates", "projects", "schedules", "messages", "intents", "memory", "settings", "history"]);

interface Route {
  page: Page;
  /** Everything after "page/", including any "?query" of its own (#history/<agent>?task=…). */
  sub: string;
  /** The query right after the page name: "project=…" for #tasks?project=…. */
  query: string;
}

/** Old settings aliases, legacy work-embedded L1 routes, and the removed Runs, Chat and Needs you pages land on a page that still exists. */
function retiredHash(shown: string): string {
  if (shown === "bots" || shown.startsWith("bots/") || shown.startsWith("bots?")) {
    return `employee${shown.slice("bots".length)}`;
  }
  if (shown === "work/view/bots" || shown.startsWith("work/view/bots/") || shown.startsWith("work/view/bots?")) {
    return `employee${shown.slice("work/view/bots".length)}`;
  }
  if (shown === "work/view/employee" || shown.startsWith("work/view/employee/") || shown.startsWith("work/view/employee?")) {
    return shown.slice("work/view/".length);
  }
  if (shown === "work/view/settings" || shown.startsWith("work/view/settings/") || shown.startsWith("work/view/settings?")) {
    shown = shown.slice("work/view/".length);
  }
  const settingsPage = /^settings(?:\/([^/?]*))?(?:[/?]|$)/.exec(shown);
  if (settingsPage && !isSettingsPage(settingsPage[1] ?? "")) return `settings/${DEFAULT_SETTINGS_PAGE}`;
  if (shown === "runs" || shown.startsWith("runs/") || shown.startsWith("runs?")) {
    const role = decodeURIComponent(/^runs\/([^/?]*)/.exec(shown)?.[1] ?? "");
    return historyHref("", null, isHistoryRole(role) ? role : null).slice(1);
  }
  if (shown === "chat" || shown.startsWith("chat/") || shown.startsWith("chat?")) {
    const q = shown.indexOf("?");
    const target = q >= 0 ? new URLSearchParams(shown.slice(q + 1)).get("target") : null;
    if (target?.startsWith("planner-") && target.length > "planner-".length) {
      return `work/task/${encodeURIComponent(target.slice("planner-".length))}`;
    }
    return "work/manager";
  }
  if (shown === "todo" || shown.startsWith("todo/") || shown.startsWith("todo?")) {
    return "work/manager";
  }
  if (shown === "incidents" || shown.startsWith("incidents/") || shown.startsWith("incidents?")) {
    return `work/view/${shown}`;
  }
  return shown;
}

type WorkTopTabId = "work" | "dashboard" | "tasks" | "ledger" | "schedules" | "messages" | "memory" | "intents" | "incidents";

const WORK_TABS: { page: WorkTopTabId; zh: string; en: string; icon: React.ElementType }[] = [
  { page: "work", zh: "会话", en: "Sessions", icon: MessageSquare },
  { page: "dashboard", zh: "概览", en: "Overview", icon: LayoutDashboard },
  { page: "tasks", zh: "任务", en: "Tasks", icon: ListTodo },
  { page: "ledger", zh: "账本", en: "Ledger", icon: BookOpen },
  { page: "schedules", zh: "定时", en: "Schedules", icon: CalendarClock },
  { page: "messages", zh: "消息流", en: "Messages", icon: Radio },
  { page: "memory", zh: "记忆", en: "Memory", icon: BrainCircuit },
  { page: "intents", zh: "意图", en: "Intents", icon: ListChecks },
  { page: "incidents", zh: "故障", en: "Incidents", icon: ShieldAlert },
];

const WORK_TAB_PAGES = new Set<Page>(["work", "dashboard", "tasks", "ledger", "gates", "schedules", "messages", "memory", "intents"]);
const WORK_EMBEDDED_TABS = new Set<WorkTopTabId>(["dashboard", "tasks", "ledger", "schedules", "messages", "memory", "intents", "incidents"]);

function workTopTabFor(route: Route): WorkTopTabId {
  if (WORK_EMBEDDED_TABS.has(route.page as WorkTopTabId)) {
    return route.page as WorkTopTabId;
  }
  if (route.page === "work") {
    const sel = workSelection(route.sub);
    if (sel?.kind === "view" && WORK_EMBEDDED_TABS.has(sel.page as WorkTopTabId)) {
      return sel.page as WorkTopTabId;
    }
  }
  return "work";
}

function WorkTopTabs({
  activePage,
  onSelect,
}: {
  activePage: WorkTopTabId;
  onSelect: (page: WorkTopTabId) => void;
}) {
  const { tx } = useWorkLocale();
  const ledger = typeof useLedger === "function"
    ? useLedger()
    : { enabled: false, count: null, stale: false, error: null, revision: 0, refresh: () => {}, changed: () => {} };
  const [intentsOn, setIntentsOn] = useState(false);
  const [incidentSummary, setIncidentSummary] = useState<IncidentSummary | null>(null);
  useEffect(() => {
    let live = true;
    intentsSettingsGet().then(
      (settings) => { if (live) setIntentsOn(settings.enabled === true); },
      () => { if (live) setIntentsOn(false); },
    );
    return () => { live = false; };
  }, []);
  useEffect(() => {
    let live = true;
    let ctrl: AbortController | null = null;
    const read = (signal?: AbortSignal) => {
      ctrl?.abort();
      const controller = new AbortController();
      ctrl = controller;
      const effectiveSignal = signal ?? controller.signal;
      return fetchIncidentSummary(effectiveSignal).then(
        (summary) => { if (live && !effectiveSignal.aborted) setIncidentSummary(summary); },
        () => { /* Keep last known count or omit badge when unavailable. */ },
      );
    };
    const stop = startRealtimeTopic(["system.changed", "attention.changed"], read, { fallbackPollMs: 30_000 });
    const onChanged = () => { void read(); };
    window.addEventListener(INCIDENTS_CHANGED_EVENT, onChanged);
    return () => {
      live = false;
      ctrl?.abort();
      stop();
      window.removeEventListener(INCIDENTS_CHANGED_EVENT, onChanged);
    };
  }, []);

  const visibleTabs = WORK_TABS.filter((tab) => {
    if (tab.page === "ledger") return ledger.enabled || activePage === "ledger";
    if (tab.page === "intents") return intentsOn || activePage === "intents";
    return true;
  });

  return (
    <div
      role="tablist"
      aria-label={tx("工作台视图", "Work views")}
      className="flex h-10 min-w-0 max-w-full shrink-0 items-center gap-1 overflow-x-auto overscroll-x-contain whitespace-nowrap border-b border-border/70 bg-background/90 px-3"
    >
      {visibleTabs.map(({ page, zh, en, icon: Icon }) => {
        const active = activePage === page;
        const label = tx(zh, en);
        return (
          <button
            key={page}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onSelect(page)}
            className={cn(
              "relative inline-flex h-7 shrink-0 whitespace-nowrap items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-9",
              active
                ? "bg-muted/85 text-foreground shadow-[0_1px_2px_rgba(0,0,0,0.04)]"
                : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
            )}
          >
            <Icon className="h-3.5 w-3.5 shrink-0 opacity-80" aria-hidden="true" />
            <span>{label}</span>
            {page === "ledger" && ledger.count === null && (
              <span aria-label={tx("待处理数量未知", "Pending count unknown")} className="text-[11px] text-muted-foreground">?</span>
            )}
            {page === "ledger" && ledger.count !== null && ledger.count > 0 && (
              <Badge
                variant="warning"
                aria-label={tx(`${ledger.count} 项待你处理`, `${ledger.count} items need your attention`)}
                className="h-4 min-w-4 justify-center px-1 py-0 text-[10px] leading-none tabular-nums"
              >
                {ledger.count > 99 ? "99+" : ledger.count}
              </Badge>
            )}
            {page === "ledger" && ledger.stale && (
              <span className="text-[10px] text-muted-foreground">{tx("暂无法刷新", "Unable to refresh")}</span>
            )}
            {page === "incidents" && incidentSummary && incidentSummary.active > 0 && (
              <Badge
                variant={incidentSummary.open > 0 ? "destructive" : "warning"}
                aria-label={tx(`${incidentSummary.active} 项活跃故障`, `${incidentSummary.active} active incidents`)}
                className="h-4 min-w-4 justify-center px-1 py-0 text-[10px] leading-none tabular-nums"
              >
                {incidentSummary.active > 99 ? "99+" : incidentSummary.active}
              </Badge>
            )}
          </button>
        );
      })}
    </div>
  );
}

function readHash(): Route {
  const shown = window.location.hash.replace(/^#\/?/, "");
  const raw = retiredHash(shown);
  if (raw !== shown) window.history.replaceState(null, "", `#${raw}`);
  const cut = raw.search(/[/?]/);
  const pagePart = (cut >= 0 ? raw.slice(0, cut) : raw) as Page;
  const rest = cut >= 0 ? raw.slice(cut) : "";
  const sub = rest.startsWith("/") ? rest.slice(1) : "";
  const query = rest.startsWith("?") ? rest.slice(1) : "";
  return { page: PAGES.has(pagePart) ? pagePart : "dashboard", sub, query };
}

function App() {
  useThemePreference();
  const { tx } = useWorkLocale();
  const [route, setRoute] = useState<Route>(readHash);

  useEffect(() => {
    const onHash = () => setRoute(readHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // Below the lg breakpoint the sidebar collapses into a drawer; choosing a page or project closes it.
  const [navOpen, setNavOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [workFullScreen, setWorkFullScreen] = useState(false);
  const isPopout = new URLSearchParams(window.location.search).get("popout") === "1";
  const hideChrome = isPopout || (route.page === "work" && workFullScreen);
  useEffect(() => {
    if (!navOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNavOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navOpen]);

  const navigate = useCallback((p: Page) => {
    window.location.hash = p;
  }, []);

  const navigateSub = useCallback((p: Page, sub: string, query = "", replace = false, from?: string) => {
    const hash = (sub ? `${p}/${sub}` : p) + (query ? `?${query}` : "");
    if (replace) {
      if (from !== undefined) {
        // A replace only refines the entry its caller rendered; a newer navigation wins.
        const live = readHash();
        if (live.page !== p || live.sub !== sub || live.query !== from) {
          setRoute(live);
          return;
        }
      }
      window.history.replaceState(null, "", `#${hash}`);
    } else window.location.hash = hash;
    setRoute(readHash());
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.repeat || !(e.metaKey || e.ctrlKey) || e.altKey) return;
      const key = e.key.toLowerCase();
      if (key === "k") {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
      } else if (key === ",") {
        e.preventDefault();
        setPaletteOpen(false);
        setNavOpen(false);
        navigateSub("settings", DEFAULT_SETTINGS_PAGE);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navigateSub, route.page]);

  useEffect(() => {
    const clampRootScroll = () => {
      if (window.scrollX !== 0 || window.scrollY !== 0) {
        window.scrollTo(0, 0);
      }
    };
    clampRootScroll();
    window.addEventListener("scroll", clampRootScroll, { passive: true });
    return () => window.removeEventListener("scroll", clampRootScroll);
  }, [route.page, route.sub, route.query]);

  // Once the session ended nothing else renders: unmounting the pages stops every poller and stream.
  if (useSessionEnded()) {
    return (
      <div className="relative flex h-dvh w-screen items-center justify-center overflow-hidden overscroll-none bg-background p-4">
        <SessionEndedBanner />
      </div>
    );
  }

  return (
    <WaitingGatesProvider>
    <LedgerProvider>
    <div className="relative flex h-dvh w-screen overflow-hidden overscroll-none bg-[var(--surface-bg)] lg:bg-[var(--surface-shell)]">
      {!isPopout && (
        <Sidebar
          activePage={route.page}
          activeSettingsPage={route.page === "settings" ? (route.sub.split("/")[0] as SettingsPageId) : null}
          activeProjectId={
            route.page === "projects"
              ? route.sub.split("/")[0] || null
              : route.page === "work"
                ? (() => {
                    const sel = workSelection(route.sub);
                    return sel?.kind === "project" ? sel.projectId : null;
                  })()
                : route.page === "tasks" && !route.sub
                  ? new URLSearchParams(route.query).get("project")
                  : null
          }
          onNavigate={(p) => {
            setNavOpen(false);
            navigate(p);
          }}
          onOpenProject={(id) => {
            setNavOpen(false);
            navigateSub("projects", id);
          }}
          onOpenSettings={(id) => {
            setNavOpen(false);
            navigateSub("settings", id);
          }}
          onOpenCommandPalette={() => {
            setNavOpen(false);
            setPaletteOpen(true);
          }}
          open={navOpen}
          onClose={() => setNavOpen(false)}
          hidden={hideChrome || undefined}
        />
      )}
      {navOpen && !hideChrome && (
        <div aria-hidden="true" onClick={() => setNavOpen(false)} className="fixed inset-0 z-30 bg-black/50 lg:hidden" />
      )}
      <div className={cn("flex min-w-0 flex-1 flex-col", !hideChrome && "lg:py-1.5 lg:pr-1.5")}>
      <div
        className={cn(
          "relative flex min-h-0 flex-1 flex-col overflow-hidden bg-background",
          !hideChrome && "lg:rounded-xl lg:border lg:border-border lg:shadow-[0_1px_3px_rgba(0,0,0,0.08)]",
        )}
      >
        <header className={hideChrome ? "hidden" : "flex h-12 shrink-0 items-center gap-2 border-b border-border bg-card px-2 lg:hidden"}>
          <button
            type="button"
            onClick={() => setNavOpen(true)}
            aria-label={tx("打开导航", "Open navigation")}
            aria-controls={SIDEBAR_ID}
            aria-expanded={navOpen}
            className="flex h-11 w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <Menu className="h-5 w-5" />
          </button>
          <span className="text-sm font-semibold tracking-tight">Looper</span>
        </header>
        <ClaudeCheckBanner />
        <DrainBanner />
        <DegradedBanner />
        {!hideChrome && WORK_TAB_PAGES.has(route.page) && (
          <WorkTopTabs
            activePage={workTopTabFor(route)}
            onSelect={(tab) => {
              if (tab === "incidents") {
                navigateSub("work", workViewSub("incidents"));
              } else if (route.page === "work") {
                if (tab === "work") navigateSub("work", "manager");
                else navigateSub("work", workViewSub(tab));
              } else {
                navigate(tab);
              }
            }}
          />
        )}
        <main className="relative min-h-0 flex-1 overflow-hidden">
          <RouteErrorBoundary
            resetKey={route.page}
            title={tx("页面加载失败", "Failed to load view")}
            detail={tx(
              "可能是服务刚刚更新或网络波动，请重新加载页面。",
              "The service may have just updated or the network dropped. Reload to get the latest view.",
            )}
            reloadLabel={tx("重新加载", "Reload")}
          >
          <Suspense fallback={<PageLoadingFallback />}>
          {route.page === "dashboard" && (
            <div className="relative h-full overflow-y-auto overscroll-contain p-6"><DashboardPage /></div>
          )}
          {route.page === "work" && (
            <div className="relative h-full overflow-hidden">
              <WorkPage
                sub={route.sub}
                onNavigate={(next, replace) => navigateSub("work", next, "", replace ?? false)}
                onOpenProject={(id) => navigateSub("work", workProjectSub(id))}
                onFullScreenChange={setWorkFullScreen}
                commandPaletteManaged
              />
            </div>
          )}
          {route.page === "employee" && (
            <div className="relative h-full overflow-hidden">
              <DigitalEmployeeHubPage
                sub={route.sub}
                query={route.query}
                onNavigate={(nextSub, nextQuery, replace) =>
                  navigateSub("employee", nextSub, nextQuery ?? "", replace ?? false)
                }
              />
            </div>
          )}
          {route.page === "tasks" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <TasksPage
                sub={route.sub}
                query={route.query}
                onNavigate={(sub, query) => navigateSub("tasks", sub, query)}
              />
            </div>
          )}
          {route.page === "projects" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <ProjectPage
                key={route.sub.split("/")[0]}
                sub={route.sub}
                onNavigate={(sub) => navigateSub("projects", sub)}
              />
            </div>
          )}
          {route.page === "schedules" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <SchedulesPage
                sub={route.sub}
                query={route.query}
                onNavigate={(sub, query) => navigateSub("schedules", sub, query)}
              />
            </div>
          )}
          {route.page === "messages" && (
            <div className="relative h-full overflow-y-auto overscroll-contain p-6"><MessageStreamPage query={route.query} /></div>
          )}
          {route.page === "ledger" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <LedgerPage query={route.query} onQuery={(q, replace) => navigateSub("ledger", "", q, replace, route.query)} />
            </div>
          )}
          {route.page === "intents" && (
            <div className="relative h-full overflow-y-auto overscroll-contain"><IntentsPage /></div>
          )}
          {route.page === "memory" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <MemoryPage sub={route.sub} onNavigate={(sub) => navigateSub("memory", sub)} />
            </div>
          )}
          {route.page === "gates" && (
            <div className="relative h-full overflow-y-auto overscroll-contain p-6">
              <GatesPage query={route.query} onQuery={(q) => navigateSub("gates", "", q)} />
            </div>
          )}
          {route.page === "history" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <AgentHistoryPage sub={route.sub} query={route.query} />
            </div>
          )}
          {route.page === "settings" && (
            <div className="relative h-full overflow-y-auto overscroll-contain">
              <SettingsPage sub={route.sub} />
            </div>
          )}
          </Suspense>
          </RouteErrorBoundary>
        </main>
        {!(route.page === "work" && workFullScreen) && <WorkStatusBar />}
      </div>
      </div>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onNavigatePage={(p) => {
          setNavOpen(false);
          if (route.page === "work") {
            if (p === "work") {
              navigateSub("work", "manager");
              return;
            }
            const mapped = workSubFromHash(`#${p}`);
            if (mapped !== null) {
              navigateSub("work", mapped);
              return;
            }
            if (p === "dashboard") {
              navigateSub("work", workViewSub("dashboard"));
              return;
            }
          }
          navigate(p);
        }}
        onNavigateWork={(sub) => { setNavOpen(false); navigateSub("work", sub); }}
        onOpenSettings={(id) => {
          setNavOpen(false);
          navigateSub("settings", id);
        }}
      />
    </div>
    </LedgerProvider>
    </WaitingGatesProvider>
  );
}

export default App;
