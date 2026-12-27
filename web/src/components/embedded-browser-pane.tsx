import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Camera,
  ChevronDown,
  ChevronUp,
  Cookie,
  Globe,
  Hand,
  Plus,
  RefreshCw,
  Terminal,
  Wifi,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

function isPendingConfirmation(value: unknown): value is V1PendingConfirmation {
  return Boolean(
    value &&
      typeof value === "object" &&
      (value as { status?: unknown }).status === "needs_confirmation",
  );
}

export interface EmbeddedBrowserTabSummary {
  tabId: string;
  worktreeKey: string;
  sessionKey?: string;
  profileId: string;
  partitionName: string;
  url: string;
  title: string;
  state: "open" | "closed";
  humanControl: boolean;
  crashed: boolean;
}

export type EmbeddedBrowserTabEvent =
  | { type: "tab-opened"; tab: EmbeddedBrowserTabSummary }
  | { type: "tab-closed"; tabId: string; worktreeKey: string }
  | { type: "navigated"; tabId: string; url: string; title: string }
  | { type: "human-control-changed"; tabId: string; active: boolean }
  | { type: "crashed"; tabId: string; reason: string }
  | { type: "cookies-updated"; profileId: string; domains: string[] };

export interface EmbeddedBrowserBridge {
  listTabs(worktreeKey?: string): Promise<EmbeddedBrowserTabSummary[]>;
  openTab(req: {
    worktreeKey: string;
    sessionKey?: string;
    profileId?: string;
    url: string;
  }): Promise<{ ok: boolean; tab?: EmbeddedBrowserTabSummary; error?: string }>;
  closeTab(tabId: string): Promise<{ ok: boolean; error?: string }>;
  navigate(tabId: string, url: string): Promise<{ ok: boolean; url?: string; error?: string }>;
  syncBounds(req: {
    tabId: string;
    bounds: { x: number; y: number; width: number; height: number };
    visible: boolean;
  }): Promise<{ ok: boolean }>;
  setHumanControl(tabId: string, active: boolean): Promise<{ ok: boolean }>;
  importChromeCookies(req: {
    profileId: string;
    allowedDomains: string[];
    chromeProfile?: string;
  }): Promise<{
    ok: boolean;
    domains?: Array<{ domain: string; count: number; cookieNames: string[] }>;
    error?: string;
  }>;
  onTabEvent(cb: (ev: EmbeddedBrowserTabEvent) => void): () => void;
}

interface RemoteTabRow {
  tab_id: string;
  worktree_key: string;
  session_key?: string | null;
  profile_id: string;
  partition_name?: string;
  current_url: string;
  page_title?: string;
  state: "open" | "closed";
  human_control?: boolean;
}

interface FrameResponse {
  tab_id?: string;
  image_data_url?: string;
  url?: string;
  title?: string;
  captured_at?: string;
}

interface ConsoleEntry {
  seq: number;
  level: string;
  message_text: string;
  source_url?: string;
  created_at?: string;
}

interface NetworkEntry {
  seq: number;
  method: string;
  url: string;
  status_code?: number | null;
  duration_ms?: number | null;
  error_text?: string;
}

function getEmbeddedBrowserBridge(): EmbeddedBrowserBridge | null {
  const desktop = (window as unknown as {
    looperDesktop?: { embeddedBrowser?: EmbeddedBrowserBridge };
  }).looperDesktop;
  return desktop?.embeddedBrowser ?? null;
}

function normalizeRemoteTab(row: RemoteTabRow): EmbeddedBrowserTabSummary {
  return {
    tabId: row.tab_id,
    worktreeKey: row.worktree_key,
    sessionKey: row.session_key ?? undefined,
    profileId: row.profile_id || "default",
    partitionName: row.partition_name || `persist:looper-browser-${row.profile_id || "default"}`,
    url: row.current_url || "about:blank",
    title: row.page_title || "",
    state: row.state === "closed" ? "closed" : "open",
    humanControl: Boolean(row.human_control),
    crashed: false,
  };
}

const DEFAULT_PROFILES = ["default", "staging", "local-dev"];

export interface EmbeddedBrowserPaneProps {
  worktreeKey: string;
  sessionKey?: string;
  taskId?: string;
  initialUrl?: string;
  framePollMs?: number;
}

/**
 * Shared Worktree Embedded Browser Inspector tab.
 * - In Electron Desktop (`window.looperDesktop.embeddedBrowser`): overlays a sandboxed
 *   `WebContentsView` synchronized with `[data-embedded-browser-slot]` via ResizeObserver.
 * - In Web / remote mode: degrades cleanly to an on-demand 1 FPS frame stream via
 *   `/api/v1/browser/embedded_frame` (0 req/min when unmounted or hidden).
 */
export function EmbeddedBrowserPane({
  worktreeKey,
  sessionKey,
  initialUrl = "http://localhost:3000",
  framePollMs = 1000,
}: EmbeddedBrowserPaneProps) {
  const { tx } = useWorkLocale();
  const bridge = getEmbeddedBrowserBridge();
  const isDesktopHost = bridge !== null;

  const [tabs, setTabs] = useState<EmbeddedBrowserTabSummary[]>([]);
  const [activeTabId, setActiveTabId] = useState<string | null>(null);
  const [profileId, setProfileId] = useState("default");
  const [urlInput, setUrlInput] = useState(initialUrl);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [capabilityDisabled, setCapabilityDisabled] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Remote Web fallback frame state.
  const [frameSrc, setFrameSrc] = useState<string | null>(null);
  const [frameCapturedAt, setFrameCapturedAt] = useState<string>("");

  // Cookie import dialog state.
  const [cookieDialogOpen, setCookieDialogOpen] = useState(false);
  const [cookieDomainsInput, setCookieDomainsInput] = useState("");
  const [cookieBusy, setCookieBusy] = useState(false);

  // Collapsible Console / Network drawer state (collapsed by default).
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [telemetryTab, setTelemetryTab] = useState<"console" | "network">("console");
  const [consoleEntries, setConsoleEntries] = useState<ConsoleEntry[]>([]);
  const [networkEntries, setNetworkEntries] = useState<NetworkEntry[]>([]);

  const slotRef = useRef<HTMLDivElement>(null);
  const activeTab = tabs.find((t) => t.tabId === activeTabId) ?? null;

  // Sync URL bar when switching active tab.
  useEffect(() => {
    if (activeTab?.url) {
      setUrlInput(activeTab.url);
    }
  }, [activeTab?.tabId, activeTab?.url]);

  const loadTabs = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      if (bridge) {
        const list = await bridge.listTabs(worktreeKey);
        setTabs(list);
        setActiveTabId((prev) => (prev && list.some((t) => t.tabId === prev) ? prev : list[0]?.tabId ?? null));
      } else {
        const res = await callV1<{ tabs?: RemoteTabRow[] }>(
          "/api/v1/browser/embedded_tabs_list",
          { worktree_key: worktreeKey },
        );
        if (isPendingConfirmation(res)) return;
        const list = (res.tabs ?? []).filter((t) => t.state !== "closed").map(normalizeRemoteTab);
        setCapabilityDisabled(false);
        setTabs(list);
        setActiveTabId((prev) => (prev && list.some((t) => t.tabId === prev) ? prev : list[0]?.tabId ?? null));
      }
    } catch (err) {
      if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
        setCapabilityDisabled(true);
      } else {
        setError(errorText(err));
      }
    } finally {
      setLoading(false);
    }
  }, [bridge, worktreeKey]);

  useEffect(() => {
    void loadTabs();
  }, [loadTabs]);

  // Subscribe to Electron host tab events.
  useEffect(() => {
    if (!bridge) return;
    return bridge.onTabEvent((ev) => {
      if (ev.type === "tab-opened" && ev.tab.worktreeKey === worktreeKey) {
        setTabs((prev) => [...prev.filter((t) => t.tabId !== ev.tab.tabId), ev.tab]);
        setActiveTabId(ev.tab.tabId);
      } else if (ev.type === "tab-closed") {
        setTabs((prev) => prev.filter((t) => t.tabId !== ev.tabId));
        setActiveTabId((prev) => (prev === ev.tabId ? null : prev));
      } else if (ev.type === "navigated") {
        setTabs((prev) =>
          prev.map((t) => (t.tabId === ev.tabId ? { ...t, url: ev.url, title: ev.title, crashed: false } : t)),
        );
      } else if (ev.type === "human-control-changed") {
        setTabs((prev) =>
          prev.map((t) => (t.tabId === ev.tabId ? { ...t, humanControl: ev.active } : t)),
        );
      } else if (ev.type === "crashed") {
        setTabs((prev) =>
          prev.map((t) => (t.tabId === ev.tabId ? { ...t, crashed: true } : t)),
        );
      }
    });
  }, [bridge, worktreeKey]);

  // Synchronize Electron WebContentsView bounds with the placeholder slot.
  useEffect(() => {
    if (!bridge || !activeTabId) return;
    const slot = slotRef.current;
    if (!slot) return;

    const pushBounds = (visible: boolean) => {
      const rect = slot.getBoundingClientRect();
      void bridge.syncBounds({
        tabId: activeTabId,
        bounds: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
        visible: visible && !cookieDialogOpen && rect.width > 0 && rect.height > 0,
      });
    };

    pushBounds(true);

    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(() => pushBounds(true));
      observer.observe(slot);
    }
    const onResize = () => pushBounds(true);
    window.addEventListener("resize", onResize);

    return () => {
      window.removeEventListener("resize", onResize);
      observer?.disconnect();
      void bridge.syncBounds({
        tabId: activeTabId,
        bounds: { x: 0, y: 0, width: 0, height: 0 },
        visible: false,
      });
    };
  }, [bridge, activeTabId, cookieDialogOpen]);

  // Remote / Web fallback frame polling — strictly active only while mounted, tab selected, and document visible.
  const fetchFrame = useCallback(async (tabId: string) => {
    try {
      const res = await callV1<FrameResponse>("/api/v1/browser/embedded_frame", { tab_id: tabId });
      if (isPendingConfirmation(res)) return;
      if (typeof res.image_data_url === "string" && res.image_data_url.startsWith("data:image/")) {
        setFrameSrc(res.image_data_url);
      }
      if (res.captured_at) setFrameCapturedAt(res.captured_at);
    } catch (err) {
      if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
        setCapabilityDisabled(true);
      }
    }
  }, []);

  useEffect(() => {
    if (isDesktopHost || !activeTabId || capabilityDisabled) return;
    let cancelled = false;
    const tick = () => {
      if (cancelled || document.hidden) return;
      void fetchFrame(activeTabId);
    };
    tick();
    const timer = window.setInterval(tick, Math.max(500, framePollMs));
    const onVisibility = () => {
      if (!document.hidden) tick();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [isDesktopHost, activeTabId, capabilityDisabled, framePollMs, fetchFrame]);

  // Lazy-fetch Console / Network telemetry only when the drawer is expanded.
  const refreshTelemetry = useCallback(async () => {
    if (!activeTabId || capabilityDisabled) return;
    try {
      if (telemetryTab === "console") {
        const res = await callV1<{ entries?: ConsoleEntry[] }>("/api/v1/browser/console_list", {
          tab_id: activeTabId,
        });
        if (!isPendingConfirmation(res)) setConsoleEntries(res.entries ?? []);
      } else {
        const res = await callV1<{ entries?: NetworkEntry[] }>("/api/v1/browser/network_list", {
          tab_id: activeTabId,
        });
        if (!isPendingConfirmation(res)) setNetworkEntries(res.entries ?? []);
      }
    } catch {
      // Telemetry endpoint may be unavailable if Track B is not enabled yet.
    }
  }, [activeTabId, capabilityDisabled, telemetryTab]);

  useEffect(() => {
    if (telemetryOpen) {
      void refreshTelemetry();
    }
  }, [telemetryOpen, refreshTelemetry]);

  const handleOpenOrNavigate = async () => {
    const targetUrl = urlInput.trim();
    if (!targetUrl) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (bridge) {
        if (!activeTabId) {
          const res = await bridge.openTab({
            worktreeKey,
            sessionKey,
            profileId,
            url: targetUrl,
          });
          if (!res.ok || !res.tab) {
            setError(res.error || tx("无法打开内置浏览器标签页", "Failed to open embedded browser tab"));
          } else {
            setTabs((prev) => [...prev.filter((t) => t.tabId !== res.tab!.tabId), res.tab!]);
            setActiveTabId(res.tab.tabId);
          }
        } else {
          const res = await bridge.navigate(activeTabId, targetUrl);
          if (!res.ok) {
            setError(res.error || tx("页面跳转失败", "Navigation failed"));
          }
        }
      } else {
        const res = await callV1<{ tab?: RemoteTabRow }>("/api/v1/browser/embedded_tab_open", {
          worktree_key: worktreeKey,
          session_key: sessionKey,
          profile_id: profileId,
          url: targetUrl,
        });
        if (!isPendingConfirmation(res) && res.tab) {
          const norm = normalizeRemoteTab(res.tab);
          setTabs((prev) => [...prev.filter((t) => t.tabId !== norm.tabId), norm]);
          setActiveTabId(norm.tabId);
        }
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCloseTab = async (tabId: string) => {
    setError("");
    try {
      if (bridge) {
        await bridge.closeTab(tabId);
      } else {
        await callV1("/api/v1/browser/embedded_tab_close", { tab_id: tabId });
      }
      setTabs((prev) => {
        const next = prev.filter((t) => t.tabId !== tabId);
        if (activeTabId === tabId) {
          setActiveTabId(next[0]?.tabId ?? null);
          setFrameSrc(null);
        }
        return next;
      });
    } catch (err) {
      setError(errorText(err));
    }
  };

  const handleHandBackControl = async () => {
    if (!activeTabId || !bridge) return;
    await bridge.setHumanControl(activeTabId, false);
    setTabs((prev) =>
      prev.map((t) => (t.tabId === activeTabId ? { ...t, humanControl: false } : t)),
    );
  };

  const handleImportChromeCookies = async () => {
    const domains = cookieDomainsInput
      .split(/[\s,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (domains.length === 0) {
      setError(tx("请至少输入一个明确域名（不支持通配符）", "Enter at least one explicit domain (wildcards not allowed)"));
      return;
    }
    setCookieBusy(true);
    setError("");
    setNotice("");
    try {
      if (bridge) {
        const res = await bridge.importChromeCookies({
          profileId,
          allowedDomains: domains,
        });
        if (!res.ok) {
          setError(res.error || tx("导入 Chrome Cookie 失败", "Chrome cookie import failed"));
        } else {
          const total = (res.domains ?? []).reduce((sum, d) => sum + d.count, 0);
          setNotice(
            tx(
              `已为 Profile "${profileId}" 按域导入 ${total} 条 Cookie`,
              `Imported ${total} domain-scoped cookie(s) into profile "${profileId}"`,
            ),
          );
          setCookieDialogOpen(false);
          setCookieDomainsInput("");
        }
      } else {
        const res = await callV1<{ total_cookies?: number }>("/api/v1/browser/cookie_import_chrome", {
          profile_id: profileId,
          allowed_domains: domains,
        });
        if (isPendingConfirmation(res)) {
          setNotice(res.impact);
        } else {
          setNotice(
            tx(
              `已为 Profile "${profileId}" 按域导入 ${res.total_cookies ?? 0} 条 Cookie`,
              `Imported ${res.total_cookies ?? 0} domain-scoped cookie(s) into profile "${profileId}"`,
            ),
          );
        }
        setCookieDialogOpen(false);
        setCookieDomainsInput("");
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCookieBusy(false);
    }
  };

  if (capabilityDisabled) {
    return (
      <div
        data-embedded-browser-disabled=""
        className="flex flex-1 flex-col items-center justify-center gap-2 p-6 text-center text-sm text-muted-foreground"
      >
        <Globe className="h-6 w-6 opacity-60" aria-hidden="true" />
        <p className="font-medium text-foreground">
          {tx("内置共享浏览器未开启", "Embedded shared browser is disabled")}
        </p>
        <p className="max-w-sm text-xs">
          {tx(
            "请在系统设置中启用 browser.enabled 与 browser.embedded.enabled 后使用 Worktree 共享浏览器。",
            "Enable browser.enabled and browser.embedded.enabled in settings to use the Worktree shared browser.",
          )}
        </p>
      </div>
    );
  }

  return (
    <div data-embedded-browser-pane="" className="flex min-h-0 min-w-0 flex-1 flex-col bg-background">
      {/* Unified Top Toolbar */}
      <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-border/80 bg-muted/20 px-2.5 py-1.5">
        <Badge variant="outline" className="text-[10px] font-medium">
          {isDesktopHost ? tx("桌面原生视图", "Desktop Native") : tx("Web 共享帧流", "Web Frame Stream")}
        </Badge>

        <select
          aria-label={tx("浏览器 Profile", "Browser profile")}
          value={profileId}
          onChange={(e) => setProfileId(e.target.value)}
          className="h-7 rounded-md border border-border bg-background px-1.5 text-xs text-foreground"
        >
          {DEFAULT_PROFILES.map((p) => (
            <option key={p} value={p}>
              {p}
            </option>
          ))}
        </select>

        <form
          className="flex min-w-0 flex-1 items-center gap-1"
          onSubmit={(e) => {
            e.preventDefault();
            void handleOpenOrNavigate();
          }}
        >
          <input
            type="text"
            aria-label={tx("浏览器地址栏", "Browser address bar")}
            value={urlInput}
            onChange={(e) => setUrlInput(e.target.value)}
            placeholder="http://localhost:3000"
            className="h-7 min-w-0 flex-1 rounded-md border border-border bg-background px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
          />
          <Button type="submit" size="sm" variant="outline" disabled={busy} className="h-7 px-2 text-xs">
            {activeTabId ? tx("前往", "Go") : tx("打开", "Open")}
          </Button>
        </form>

        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="h-7 w-7 p-0"
          title={tx("刷新", "Refresh")}
          aria-label={tx("刷新", "Refresh")}
          onClick={() => {
            if (isDesktopHost && activeTabId) {
              void bridge?.navigate(activeTabId, urlInput);
            } else if (activeTabId) {
              void fetchFrame(activeTabId);
            } else {
              void loadTabs();
            }
          }}
        >
          <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>

        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="h-7 gap-1 px-2 text-xs"
          data-cookie-import-trigger=""
          onClick={() => setCookieDialogOpen((v) => !v)}
        >
          <Cookie className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{tx("导入 Cookie", "Cookies")}</span>
        </Button>

        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="h-7 gap-1 px-2 text-xs"
          data-telemetry-toggle=""
          onClick={() => setTelemetryOpen((v) => !v)}
        >
          <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{tx("诊断", "DevTools")}</span>
          {telemetryOpen ? <ChevronDown className="h-3 w-3" /> : <ChevronUp className="h-3 w-3" />}
        </Button>
      </div>

      {/* Tab Strip */}
      {tabs.length > 0 && (
        <div className="flex shrink-0 items-center gap-1 overflow-x-auto border-b border-border/60 bg-muted/10 px-2 py-1">
          {tabs.map((tab) => {
            const selected = tab.tabId === activeTabId;
            return (
              <div
                key={tab.tabId}
                data-browser-tab-item={tab.tabId}
                className={cn(
                  "inline-flex max-w-[200px] items-center gap-1 rounded border px-2 py-0.5 text-xs",
                  selected
                    ? "border-primary/40 bg-primary/10 text-foreground"
                    : "border-transparent bg-muted/40 text-muted-foreground hover:text-foreground",
                )}
              >
                <button
                  type="button"
                  className="truncate text-left"
                  onClick={() => setActiveTabId(tab.tabId)}
                >
                  {tab.title || tab.url}
                </button>
                <button
                  type="button"
                  aria-label={tx("关闭标签页", "Close tab")}
                  className="shrink-0 opacity-60 hover:opacity-100"
                  onClick={() => void handleCloseTab(tab.tabId)}
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
            );
          })}
          <button
            type="button"
            aria-label={tx("新建标签页", "New tab")}
            onClick={() => setActiveTabId(null)}
            className="inline-flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <Plus className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Human Takeover Indicator Banner */}
      {activeTab?.humanControl && (
        <div
          data-human-control-banner=""
          className="flex shrink-0 items-center justify-between gap-2 border-b border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-xs text-amber-800 dark:text-amber-200"
        >
          <span className="inline-flex items-center gap-1.5">
            <Hand className="h-3.5 w-3.5" aria-hidden="true" />
            {tx(
              "人工接管中：已暂停 Agent 对该标签页的自动写操作（只读快照不受影响）。",
              "Human control active: automated writes are paused for this tab.",
            )}
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-handback-control=""
            className="h-6 px-2 text-xs"
            onClick={() => void handleHandBackControl()}
          >
            {tx("交还给 Agent", "Hand back to Agent")}
          </Button>
        </div>
      )}

      {/* Crash Banner */}
      {activeTab?.crashed && (
        <div
          data-browser-crash-banner=""
          className="flex shrink-0 items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-3 py-1.5 text-xs text-destructive"
        >
          <span className="inline-flex items-center gap-1.5">
            <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
            {tx("页面渲染进程异常退出（主工作台未受影响）", "Browser view renderer exited unexpectedly")}
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-6 px-2 text-xs"
            onClick={() => void bridge?.navigate(activeTab.tabId, activeTab.url)}
          >
            {tx("重新加载", "Reload")}
          </Button>
        </div>
      )}

      {/* Dismissible Alerts */}
      {error && (
        <div
          role="alert"
          className="flex shrink-0 items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-3 py-1.5 text-xs text-destructive"
        >
          <span className="truncate">{error}</span>
          <button type="button" aria-label={tx("关闭提示", "Dismiss")} onClick={() => setError("")}>
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}
      {notice && (
        <div
          role="status"
          className="flex shrink-0 items-center justify-between gap-2 border-b border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-xs text-emerald-800 dark:text-emerald-200"
        >
          <span className="truncate">{notice}</span>
          <button type="button" aria-label={tx("关闭提示", "Dismiss")} onClick={() => setNotice("")}>
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Domain-Scoped Chrome Cookie Import Panel */}
      {cookieDialogOpen && (
        <div
          data-cookie-import-panel=""
          className="shrink-0 space-y-2 border-b border-border bg-muted/30 px-3 py-2.5 text-xs"
        >
          <div className="flex items-center justify-between">
            <span className="font-medium text-foreground">
              {tx(
                `从系统 Chrome 按域只读导入 Cookie → Profile "${profileId}"`,
                `Read-only Chrome Cookie Import → Profile "${profileId}"`,
              )}
            </span>
            <button type="button" onClick={() => setCookieDialogOpen(false)} aria-label={tx("关闭", "Close")}>
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          <p className="text-muted-foreground">
            {tx(
              "仅读取显式指定域名（逗号或空格分隔，严禁通配符），绝不触碰日常 Chrome 窗口，响应不回显原始值。",
              "Specify explicit hostnames (comma/space separated, no wildcards). Never touches running Chrome windows or echoes raw values.",
            )}
          </p>
          <div className="flex items-center gap-1.5">
            <input
              type="text"
              aria-label={tx("允许域名列表", "Allowed domains")}
              value={cookieDomainsInput}
              onChange={(e) => setCookieDomainsInput(e.target.value)}
              placeholder="app.example.com, localhost"
              className="h-7 flex-1 rounded-md border border-border bg-background px-2 text-xs text-foreground"
            />
            <Button
              type="button"
              size="sm"
              disabled={cookieBusy}
              className="h-7 px-2.5 text-xs"
              onClick={() => void handleImportChromeCookies()}
            >
              {cookieBusy ? tx("导入中…", "Importing…") : tx("导入/刷新", "Import / Refresh")}
            </Button>
          </div>
        </div>
      )}

      {/* Main Viewport: Electron Native Slot OR Remote Web Frame Stream */}
      <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden bg-muted/10">
        {isDesktopHost ? (
          <div
            ref={slotRef}
            data-embedded-browser-slot=""
            className="flex min-h-0 flex-1 items-center justify-center text-xs text-muted-foreground"
          >
            {!activeTabId && !loading && (
              <span>
                {tx("输入地址并点击「打开」以在隔离分区中加载页面", "Enter a URL and click Open to launch an isolated browser view")}
              </span>
            )}
          </div>
        ) : (
          <div
            data-embedded-browser-web-fallback=""
            className="flex min-h-0 flex-1 flex-col items-center justify-center overflow-auto p-2"
          >
            {frameSrc ? (
              <img
                src={frameSrc}
                alt={activeTab?.title || activeTab?.url || tx("共享浏览器画面", "Shared browser frame")}
                className="max-h-full max-w-full rounded border border-border object-contain shadow-sm"
              />
            ) : (
              <div className="flex flex-col items-center gap-1.5 text-xs text-muted-foreground">
                <Camera className="h-5 w-5 opacity-60" aria-hidden="true" />
                <span>
                  {activeTabId
                    ? tx("等待共享浏览器视口帧…", "Waiting for shared browser frame…")
                    : tx("输入地址并点击「打开」以启动共享浏览器会话", "Enter a URL and click Open to start a shared browser session")}
                </span>
              </div>
            )}
            {frameCapturedAt && (
              <span className="mt-1 text-[10px] text-muted-foreground">
                {tx("最近帧：", "Last frame: ")} {frameCapturedAt}
              </span>
            )}
          </div>
        )}
      </div>

      {/* Collapsible Console / Network Telemetry Drawer */}
      {telemetryOpen && (
        <div
          data-embedded-browser-telemetry=""
          className="flex h-40 shrink-0 flex-col border-t border-border bg-background text-xs"
        >
          <div className="flex items-center justify-between border-b border-border/70 px-2.5 py-1">
            <div className="flex items-center gap-1">
              <button
                type="button"
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium",
                  telemetryTab === "console" ? "bg-primary/15 text-primary" : "text-muted-foreground",
                )}
                onClick={() => setTelemetryTab("console")}
              >
                <Terminal className="h-3 w-3" />
                <span>Console ({consoleEntries.length})</span>
              </button>
              <button
                type="button"
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium",
                  telemetryTab === "network" ? "bg-primary/15 text-primary" : "text-muted-foreground",
                )}
                onClick={() => setTelemetryTab("network")}
              >
                <Wifi className="h-3 w-3" />
                <span>Network ({networkEntries.length})</span>
              </button>
            </div>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="h-6 px-2 text-[11px]"
              onClick={() => void refreshTelemetry()}
            >
              {tx("刷新", "Refresh")}
            </Button>
          </div>
          <div className="flex-1 overflow-y-auto p-2 font-mono text-[11px]">
            {telemetryTab === "console" ? (
              consoleEntries.length === 0 ? (
                <p className="text-muted-foreground">{tx("暂无 Console 日志", "No console entries")}</p>
              ) : (
                consoleEntries.map((entry) => (
                  <div key={entry.seq} className="truncate py-0.5">
                    <span className="mr-1.5 font-semibold uppercase text-muted-foreground">[{entry.level}]</span>
                    <span>{entry.message_text}</span>
                  </div>
                ))
              )
            ) : networkEntries.length === 0 ? (
              <p className="text-muted-foreground">{tx("暂无 Network 记录", "No network entries")}</p>
            ) : (
              networkEntries.map((entry) => (
                <div key={entry.seq} className="truncate py-0.5">
                  <span className="mr-1.5 font-semibold">{entry.method}</span>
                  <span className="mr-1.5 text-muted-foreground">{entry.status_code ?? "ERR"}</span>
                  <span>{entry.url}</span>
                </div>
              ))
            )}
          </div>
        </div>
      )}
    </div>
  );
}
