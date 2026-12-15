import { useCallback, useEffect, useState } from "react";
import { Menu } from "lucide-react";
import { cn } from "@/lib/utils";
import { useThemePreference } from "@/lib/theme";
import { Sidebar, SIDEBAR_ID, type Page } from "@/components/sidebar";
import { CommandPalette } from "@/components/command-palette";
import { ClaudeCheckBanner } from "@/components/claude-check-banner";
import { DrainBanner } from "@/components/drain-banner";
import { DegradedBanner } from "@/components/degraded-banner";
import { SessionEndedBanner } from "@/components/session-ended-banner";
import { useSessionEnded } from "@/lib/session";
import { WaitingGatesProvider } from "@/lib/use-waiting-gates";
import { LedgerProvider } from "@/lib/use-ledger";
import { DashboardPage } from "@/pages/dashboard";
import { TasksPage } from "@/pages/tasks";
import { GatesPage } from "@/pages/gates";
import { SchedulesPage } from "@/pages/schedules";
import { MessageStreamPage } from "@/pages/message-stream";
import { IntentsPage } from "@/pages/intents";
import { MemoryPage } from "@/pages/memory";
import { LedgerPage } from "@/pages/ledger";
import { SettingsPage } from "@/pages/settings";
import { AgentHistoryPage, historyHref, isHistoryRole } from "@/pages/agent-history";
import { ProjectPage } from "@/pages/project";
import { WorkPage } from "@/pages/work";
import { DEFAULT_SETTINGS_PAGE, isSettingsPage, type SettingsPageId } from "@/lib/settings-pages";

const PAGES = new Set<Page>(["dashboard", "work", "tasks", "ledger", "gates", "projects", "schedules", "messages", "intents", "memory", "settings", "history"]);

interface Route {
  page: Page;
  /** Everything after "page/", including any "?query" of its own (#history/<agent>?task=…). */
  sub: string;
  /** The query right after the page name: "project=…" for #tasks?project=…. */
  query: string;
}

/** Old settings aliases, and the removed Runs, Chat and Needs you pages, land on a page that still exists. */
function retiredHash(shown: string): string {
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
  return shown;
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
  const hideChrome = route.page === "work" && workFullScreen;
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
  }, [navigateSub]);

  // Once the session ended nothing else renders: unmounting the pages stops every poller and stream.
  if (useSessionEnded()) {
    return (
      <div className="flex h-dvh w-screen items-center justify-center bg-background p-4">
        <SessionEndedBanner />
      </div>
    );
  }

  return (
    <WaitingGatesProvider>
    <LedgerProvider>
    <div className="flex h-dvh w-screen overflow-hidden bg-[var(--surface-shell)]">
      <Sidebar
        activePage={route.page}
        activeSettingsPage={route.page === "settings" ? (route.sub.split("/")[0] as SettingsPageId) : null}
        activeProjectId={
          route.page === "projects"
            ? route.sub.split("/")[0] || null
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
      {navOpen && !hideChrome && (
        <div aria-hidden="true" onClick={() => setNavOpen(false)} className="fixed inset-0 z-30 bg-black/50 lg:hidden" />
      )}
      <div className={cn("flex min-w-0 flex-1 flex-col", !hideChrome && "lg:py-1.5 lg:pr-1.5")}>
      <div
        className={cn(
          "flex min-h-0 flex-1 flex-col overflow-hidden bg-background",
          !hideChrome && "lg:rounded-xl lg:border lg:border-border lg:shadow-[0_1px_3px_rgba(0,0,0,0.08)]",
        )}
      >
        <header className={hideChrome ? "hidden" : "flex h-12 shrink-0 items-center gap-2 border-b border-border bg-card px-2 lg:hidden"}>
          <button
            type="button"
            onClick={() => setNavOpen(true)}
            aria-label="Open navigation"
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
        <main className="min-h-0 flex-1 overflow-hidden">
          {route.page === "dashboard" && (
            <div className="h-full overflow-y-auto p-6"><DashboardPage /></div>
          )}
          {route.page === "work" && (
            <div className="h-full">
              <WorkPage
                sub={route.sub}
                onNavigate={(next, replace) => navigateSub("work", next, "", replace ?? false)}
                onFullScreenChange={setWorkFullScreen}
                commandPaletteManaged
              />
            </div>
          )}
          {route.page === "tasks" && (
            <div className="h-full overflow-y-auto">
              <TasksPage
                sub={route.sub}
                query={route.query}
                onNavigate={(sub, query) => navigateSub("tasks", sub, query)}
              />
            </div>
          )}
          {route.page === "projects" && (
            <div className="h-full overflow-y-auto">
              <ProjectPage
                key={route.sub.split("/")[0]}
                sub={route.sub}
                onNavigate={(sub) => navigateSub("projects", sub)}
              />
            </div>
          )}
          {route.page === "schedules" && (
            <div className="h-full overflow-y-auto">
              <SchedulesPage
                sub={route.sub}
                query={route.query}
                onNavigate={(sub, query) => navigateSub("schedules", sub, query)}
              />
            </div>
          )}
          {route.page === "messages" && (
            <div className="h-full overflow-y-auto p-6"><MessageStreamPage query={route.query} /></div>
          )}
          {route.page === "ledger" && (
            <div className="h-full overflow-y-auto">
              <LedgerPage query={route.query} onQuery={(q, replace) => navigateSub("ledger", "", q, replace, route.query)} />
            </div>
          )}
          {route.page === "intents" && (
            <div className="h-full overflow-y-auto"><IntentsPage /></div>
          )}
          {route.page === "memory" && (
            <div className="h-full overflow-y-auto">
              <MemoryPage sub={route.sub} onNavigate={(sub) => navigateSub("memory", sub)} />
            </div>
          )}
          {route.page === "gates" && (
            <div className="h-full overflow-y-auto p-6">
              <GatesPage query={route.query} onQuery={(q) => navigateSub("gates", "", q)} />
            </div>
          )}
          {route.page === "history" && (
            <div className="h-full overflow-y-auto">
              <AgentHistoryPage sub={route.sub} query={route.query} />
            </div>
          )}
          {route.page === "settings" && (
            <div className="h-full overflow-y-auto">
              <SettingsPage sub={route.sub} />
            </div>
          )}
        </main>
      </div>
      </div>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onNavigatePage={(p) => { setNavOpen(false); navigate(p); }}
        onNavigateWork={(sub) => { setNavOpen(false); navigateSub("work", sub); }}
        onOpenSettings={(id) => { setNavOpen(false); navigateSub("settings", id); }}
      />
    </div>
    </LedgerProvider>
    </WaitingGatesProvider>
  );
}

export default App;
