import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Camera,
  ChevronDown,
  ChevronUp,
  Cookie,
  Crosshair,
  Globe,
  Hand,
  MessageSquarePlus,
  Plus,
  RefreshCw,
  Sparkles,
  SquareDashedMousePointer,
  Terminal,
  Trash2,
  Wifi,
  X,
} from "lucide-react";
import { PageAnnotationDrawer } from "@/components/page-annotation-drawer";
import {
  PageAnnotationComposer,
  type PageAnnotationDraft,
  WebFrameAnnotationCanvas,
} from "@/components/page-annotation-overlay";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  type AnnotationSelectionMode,
  type AnnotationSeverity,
  type AnnotationUpdatedSseEvent,
  type PageAnnotation,
  createPageAnnotation,
  injectPageAnnotations,
  listPageAnnotations,
  updatePageAnnotation,
} from "@/lib/api-browser-annotations";
import { useWorkLocale } from "@/lib/i18n";
import { realtimeHub } from "@/lib/realtime-hub";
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

export interface PickedPageElement {
  selectionMode: AnnotationSelectionMode;
  cssSelector: string;
  axRole: string;
  axName: string;
  elementTextExcerpt: string;
  viewportRect: { x: number; y: number; width: number; height: number };
  pageUrl: string;
  pageTitle: string;
  cropDataUrl?: string;
}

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
  reloadTab?(tabId: string): Promise<{ ok: boolean; error?: string }>;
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
  clearDomainCookies?(
    profileId: string,
    domain: string,
  ): Promise<{ ok: boolean; removedCount?: number; error?: string }>;
  startElementPicker?(
    tabId: string,
    mode: AnnotationSelectionMode,
  ): Promise<{ ok: boolean; picked?: PickedPageElement; error?: string }>;
  cancelElementPicker?(tabId: string): Promise<{ ok: boolean }>;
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
  image_base64?: string;
  media_type?: string;
  url?: string;
  title?: string;
  captured_at?: string;
}

interface StoredCookieDomain {
  domain: string;
  count: number;
  updated_at?: string;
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

export function resolveFrameDataUrl(res: FrameResponse): string | null {
  if (typeof res.image_data_url === "string" && res.image_data_url.startsWith("data:image/")) {
    return res.image_data_url;
  }
  if (typeof res.image_base64 === "string" && res.image_base64.trim().length > 0) {
    const raw = res.image_base64.trim();
    if (raw.startsWith("data:image/")) return raw;
    const mediaType =
      typeof res.media_type === "string" && res.media_type.startsWith("image/")
        ? res.media_type
        : "image/png";
    return `data:${mediaType};base64,${raw}`;
  }
  return null;
}

export function extractValidHostname(rawUrl?: string): string {
  if (!rawUrl || typeof rawUrl !== "string") return "";
  try {
    const parsed = new URL(rawUrl.trim());
    const host = parsed.hostname.trim().toLowerCase();
    if (!host || host.includes("*")) return "";
    return host;
  } catch {
    return "";
  }
}

const DEFAULT_PROFILES = ["default", "staging", "local-dev"];
const AUTO_REFRESH_DEBOUNCE_MS = 800;
const WORKER_FIX_ACTIVITY_KINDS = new Set([
  "step_completed",
  "worker_completed",
  "work_result",
  "commit",
  "turn_completed",
  "task_completed",
  "worker_done",
]);

function autoRefreshStorageKey(worktreeKey: string): string {
  return `looper.embeddedBrowser.autoRefresh:${worktreeKey}`;
}

function loadAutoRefreshPref(worktreeKey: string): boolean {
  try {
    const stored = window.localStorage.getItem(autoRefreshStorageKey(worktreeKey));
    if (stored === "0" || stored === "false") return false;
    return true;
  } catch {
    return true;
  }
}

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
  taskId,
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

  // Auto-refresh on Worker fix (default ON, persisted per worktreeKey).
  const [autoRefreshOnFix, setAutoRefreshOnFix] = useState<boolean>(() =>
    loadAutoRefreshPref(worktreeKey),
  );

  // Cookie import dialog state.
  const [cookieDialogOpen, setCookieDialogOpen] = useState(false);
  const [cookieDomainsInput, setCookieDomainsInput] = useState("");
  const [cookieBusy, setCookieBusy] = useState(false);
  const [storedCookieDomains, setStoredCookieDomains] = useState<StoredCookieDomain[]>([]);

  // Page annotations state (drawer collapsed by default).
  const [pickMode, setPickMode] = useState<AnnotationSelectionMode>("element");
  const [annotating, setAnnotating] = useState(false);
  const [annotationDraft, setAnnotationDraft] = useState<PageAnnotationDraft | null>(null);
  const [annotationDrawerOpen, setAnnotationDrawerOpen] = useState(false);
  const [annotations, setAnnotations] = useState<PageAnnotation[]>([]);
  const [annotationBusyId, setAnnotationBusyId] = useState<string | null>(null);
  const [annotationBulkBusy, setAnnotationBulkBusy] = useState(false);
  const [composerBusy, setComposerBusy] = useState(false);

  // Collapsible Console / Network drawer state (collapsed by default).
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [telemetryTab, setTelemetryTab] = useState<"console" | "network">("console");
  const [consoleEntries, setConsoleEntries] = useState<ConsoleEntry[]>([]);
  const [networkEntries, setNetworkEntries] = useState<NetworkEntry[]>([]);

  const slotRef = useRef<HTMLDivElement>(null);
  const webFrameImgRef = useRef<HTMLImageElement>(null);
  const activeTab = tabs.find((t) => t.tabId === activeTabId) ?? null;

  const autoRefreshRef = useRef(autoRefreshOnFix);
  autoRefreshRef.current = autoRefreshOnFix;
  const activeTabRef = useRef(activeTab);
  activeTabRef.current = activeTab;
  const annotatingRef = useRef(annotating);
  annotatingRef.current = annotating;
  const annotationDraftRef = useRef(annotationDraft);
  annotationDraftRef.current = annotationDraft;

  useEffect(() => {
    setAutoRefreshOnFix(loadAutoRefreshPref(worktreeKey));
  }, [worktreeKey]);

  const toggleAutoRefresh = () => {
    setAutoRefreshOnFix((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(autoRefreshStorageKey(worktreeKey), next ? "1" : "0");
      } catch {
        // Ignore storage quota / private mode failures.
      }
      return next;
    });
  };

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

    const overlayBlockingNativeView = cookieDialogOpen || annotationDraft !== null;

    const pushBounds = (visible: boolean) => {
      const rect = slot.getBoundingClientRect();
      void bridge.syncBounds({
        tabId: activeTabId,
        bounds: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
        visible: visible && !overlayBlockingNativeView && rect.width > 0 && rect.height > 0,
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
  }, [bridge, activeTabId, cookieDialogOpen, annotationDraft]);

  // Remote / Web fallback frame polling — strictly active only while mounted, tab selected, and document visible.
  const fetchFrame = useCallback(async (tabId: string) => {
    try {
      const res = await callV1<FrameResponse>("/api/v1/browser/embedded_frame", { tab_id: tabId });
      if (isPendingConfirmation(res)) return;
      const resolvedSrc = resolveFrameDataUrl(res);
      if (resolvedSrc) {
        setFrameSrc(resolvedSrc);
      }
      if (res.url || res.title) {
        setTabs((prev) =>
          prev.map((t) =>
            t.tabId === tabId
              ? {
                  ...t,
                  url: typeof res.url === "string" && res.url ? res.url : t.url,
                  title: typeof res.title === "string" && res.title ? res.title : t.title,
                }
              : t,
          ),
        );
      }
      setFrameCapturedAt(res.captured_at || new Date().toLocaleTimeString());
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

  // Reload helper shared by Refresh button, Crash reload, and Worker auto-refresh.
  const reloadActiveTab = useCallback(
    async (tab: EmbeddedBrowserTabSummary) => {
      if (bridge) {
        if (typeof bridge.reloadTab === "function") {
          await bridge.reloadTab(tab.tabId);
        } else {
          await bridge.navigate(tab.tabId, tab.url);
        }
      } else {
        await fetchFrame(tab.tabId);
      }
    },
    [bridge, fetchFrame],
  );

  // Lazy-load page annotations for the current worktree/tab.
  const loadAnnotations = useCallback(async () => {
    if (!activeTabId || capabilityDisabled) return;
    try {
      const list = await listPageAnnotations({
        worktree_key: worktreeKey,
        tab_id: activeTabId,
      });
      setAnnotations(list);
    } catch {
      // Annotations capability may be disabled; keep UI clean without noisy errors.
    }
  }, [activeTabId, capabilityDisabled, worktreeKey]);

  useEffect(() => {
    if (activeTabId) {
      void loadAnnotations();
    } else {
      setAnnotations([]);
    }
  }, [activeTabId, loadAnnotations]);

  // Subscribe to `browser.annotation_updated` SSE events for multi-window real-time sync.
  useEffect(() => {
    if (capabilityDisabled) return;
    return realtimeHub.subscribe(["browser.annotation_updated"], (_topic, raw) => {
      const ev = raw as unknown as AnnotationUpdatedSseEvent;
      const matchesWorktree = Boolean(ev.worktree_key && ev.worktree_key === worktreeKey);
      const matchesTab = Boolean(ev.tab_id && activeTabRef.current?.tabId === ev.tab_id);
      if (!matchesWorktree && !matchesTab) return;
      void loadAnnotations();
    });
  }, [capabilityDisabled, worktreeKey, loadAnnotations]);

  // Auto-refresh preview tab after Worker completes a fix turn (debounced 800ms, suppressed in humanControl/annotating).
  useEffect(() => {
    if (!taskId || capabilityDisabled) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const unsub = realtimeHub.subscribe(["task.activity", "live_worker.state"], (topic, data) => {
      if (data.task_id && data.task_id !== taskId) return;
      const isFixComplete =
        (topic === "task.activity" && WORKER_FIX_ACTIVITY_KINDS.has(String(data.kind ?? ""))) ||
        (topic === "live_worker.state" &&
          (data.state === "idle" || data.state === "done" || data.state === "completed"));
      if (!isFixComplete) return;
      const currentTab = activeTabRef.current;
      if (!autoRefreshRef.current || !currentTab || currentTab.humanControl) return;
      if (annotatingRef.current || annotationDraftRef.current) return;

      if (timer !== undefined) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = undefined;
        const latestTab = activeTabRef.current;
        if (!autoRefreshRef.current || !latestTab || latestTab.humanControl) return;
        if (annotatingRef.current || annotationDraftRef.current) return;
        void reloadActiveTab(latestTab);
        setNotice(tx("Worker 已更新，预览已自动刷新", "Worker updated, preview auto-refreshed"));
      }, AUTO_REFRESH_DEBOUNCE_MS);
    });
    return () => {
      unsub();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [taskId, capabilityDisabled, reloadActiveTab, tx]);

  // Load stored cookie domains & prefill active tab hostname whenever the Cookie panel opens.
  const loadStoredCookieDomains = useCallback(async () => {
    try {
      const res = await callV1<{ domains?: StoredCookieDomain[] }>(
        "/api/v1/browser/cookie_import_list",
        {},
      );
      if (!isPendingConfirmation(res)) {
        setStoredCookieDomains(res.domains ?? []);
      }
    } catch {
      // Optional endpoint when cookie store is empty or disabled.
    }
  }, []);

  useEffect(() => {
    if (!cookieDialogOpen) return;
    const host = extractValidHostname(activeTab?.url);
    if (host) {
      setCookieDomainsInput((prev) => (prev.trim() ? prev : host));
    }
    void loadStoredCookieDomains();
  }, [cookieDialogOpen, activeTab?.url, loadStoredCookieDomains]);

  // Start / cancel element picker (also bound to Cmd/Ctrl+Shift+A).
  const handleStartAnnotate = useCallback(
    async (modeOverride?: AnnotationSelectionMode) => {
      if (!activeTab) return;
      const targetMode = modeOverride ?? pickMode;
      setError("");
      setAnnotationDraft(null);

      if (bridge && typeof bridge.startElementPicker === "function") {
        setAnnotating(true);
        try {
          const res = await bridge.startElementPicker(activeTab.tabId, targetMode);
          if (res.ok && res.picked) {
            setAnnotationDraft(res.picked);
          } else if (res.error && res.error !== "cancelled") {
            setError(res.error);
          }
        } catch (err) {
          setError(errorText(err));
        } finally {
          setAnnotating(false);
        }
      } else {
        setAnnotating((v) => !v);
      }
    },
    [activeTab, bridge, pickMode],
  );

  const handleCancelAnnotate = useCallback(() => {
    if (bridge && activeTabId && typeof bridge.cancelElementPicker === "function") {
      void bridge.cancelElementPicker(activeTabId);
    }
    setAnnotating(false);
    setAnnotationDraft(null);
  }, [activeTabId, bridge]);

  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.shiftKey && ev.key.toLowerCase() === "a") {
        if (!activeTabRef.current) return;
        ev.preventDefault();
        if (annotatingRef.current) {
          handleCancelAnnotate();
        } else {
          void handleStartAnnotate();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [handleCancelAnnotate, handleStartAnnotate]);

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
      // Telemetry endpoint may be unavailable if embedded browser is not enabled.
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

  const importDomains = async (domains: string[]) => {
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
          void loadStoredCookieDomains();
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
        void loadStoredCookieDomains();
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCookieBusy(false);
    }
  };

  const handleImportChromeCookies = async () => {
    const domains = cookieDomainsInput
      .split(/[\s,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    await importDomains(domains);
  };

  const handleClearCookieDomain = async (domain: string) => {
    setCookieBusy(true);
    setError("");
    try {
      if (bridge && typeof bridge.clearDomainCookies === "function") {
        await bridge.clearDomainCookies(profileId, domain);
      }
      await callV1("/api/v1/browser/cookie_import_clear", { domain });
      setStoredCookieDomains((prev) => prev.filter((item) => item.domain !== domain));
      setNotice(
        tx(`已清空域名 "${domain}" 的导入 Cookie`, `Cleared imported cookies for "${domain}"`),
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCookieBusy(false);
    }
  };

  const formatDeliveryReceipt = (channel: string, count: number, elapsedMs?: number) => {
    const msPart = typeof elapsedMs === "number" ? ` (${Math.max(1, Math.round(elapsedMs))}ms)` : "";
    if (channel === "live_worker") {
      return tx(
        `已发送 ${count} 条页面批注至活跃 Live Worker${msPart}`,
        `Delivered ${count} page annotation(s) to Live Worker${msPart}`,
      );
    }
    if (channel === "session_queue") {
      return tx(
        `当前无活跃 Worker，已将 ${count} 条批注加入绑定会话队列（下次对话自动带入）${msPart}`,
        `No live Worker active: queued ${count} annotation(s) into bound session queue${msPart}`,
      );
    }
    return tx("未发现可发送的未处理批注", "No open annotations to deliver");
  };

  const handleSaveAnnotation = async (
    payload: { commentText: string; severity: AnnotationSeverity },
    andSend: boolean,
  ) => {
    if (!activeTab || !annotationDraft) return;
    setComposerBusy(true);
    setError("");
    const startedAt = typeof performance !== "undefined" ? performance.now() : Date.now();
    try {
      const created = await createPageAnnotation({
        tab_id: activeTab.tabId,
        worktree_key: worktreeKey,
        session_key: sessionKey ?? activeTab.sessionKey ?? null,
        selection_mode: annotationDraft.selectionMode,
        page_url: annotationDraft.pageUrl || activeTab.url,
        page_title: annotationDraft.pageTitle || activeTab.title,
        css_selector: annotationDraft.cssSelector,
        ax_role: annotationDraft.axRole,
        ax_name: annotationDraft.axName,
        element_text_excerpt: annotationDraft.elementTextExcerpt,
        viewport_rect: annotationDraft.viewportRect,
        crop_screenshot_base64: annotationDraft.cropDataUrl ?? null,
        severity: payload.severity,
        comment_text: payload.commentText,
      });

      if (andSend) {
        const res = await injectPageAnnotations({
          annotation_ids: [created.annotation_id],
          tab_id: activeTab.tabId,
          worktree_key: worktreeKey,
          session_key: sessionKey ?? activeTab.sessionKey ?? null,
          task_id: taskId ?? null,
          delivery: "steer",
        });
        const elapsed =
          (typeof performance !== "undefined" ? performance.now() : Date.now()) - startedAt;
        setNotice(formatDeliveryReceipt(res.delivery_channel, res.injected_count, elapsed));
      } else {
        setNotice(tx("已保存页面批注", "Saved page annotation"));
      }
      setAnnotationDraft(null);
      setAnnotating(false);
      void loadAnnotations();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setComposerBusy(false);
    }
  };

  const handleInjectOneAnnotation = async (annotationId: string) => {
    if (!activeTab) return;
    setAnnotationBusyId(annotationId);
    setError("");
    const startedAt = typeof performance !== "undefined" ? performance.now() : Date.now();
    try {
      const res = await injectPageAnnotations({
        annotation_ids: [annotationId],
        tab_id: activeTab.tabId,
        worktree_key: worktreeKey,
        session_key: sessionKey ?? activeTab.sessionKey ?? null,
        task_id: taskId ?? null,
        delivery: "steer",
      });
      const elapsed =
        (typeof performance !== "undefined" ? performance.now() : Date.now()) - startedAt;
      setNotice(formatDeliveryReceipt(res.delivery_channel, res.injected_count, elapsed));
      void loadAnnotations();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setAnnotationBusyId(null);
    }
  };

  const handleInjectAllOpen = async () => {
    if (!activeTab) return;
    setAnnotationBulkBusy(true);
    setError("");
    const startedAt = typeof performance !== "undefined" ? performance.now() : Date.now();
    try {
      const res = await injectPageAnnotations({
        tab_id: activeTab.tabId,
        worktree_key: worktreeKey,
        session_key: sessionKey ?? activeTab.sessionKey ?? null,
        task_id: taskId ?? null,
        delivery: "steer",
      });
      const elapsed =
        (typeof performance !== "undefined" ? performance.now() : Date.now()) - startedAt;
      setNotice(formatDeliveryReceipt(res.delivery_channel, res.injected_count, elapsed));
      void loadAnnotations();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setAnnotationBulkBusy(false);
    }
  };

  const handleDismissAnnotation = async (annotationId: string) => {
    setAnnotationBusyId(annotationId);
    setError("");
    try {
      await updatePageAnnotation({ annotation_id: annotationId, status: "dismissed" });
      setAnnotations((prev) =>
        prev.map((a) => (a.annotation_id === annotationId ? { ...a, status: "dismissed" } : a)),
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setAnnotationBusyId(null);
    }
  };

  const openAnnotationCount = annotations.filter((a) => a.status === "open").length;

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
            if (activeTab) {
              void reloadActiveTab(activeTab);
            } else {
              void loadTabs();
            }
          }}
        >
          <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
        </Button>

        {/* Annotate Mode & Picker Trigger */}
        <div className="inline-flex items-center rounded-md border border-border/80 bg-background">
          <Button
            type="button"
            size="sm"
            variant={annotating ? "default" : "ghost"}
            disabled={!activeTabId}
            data-annotate-trigger=""
            title={tx("标注页面元素 (⌘⇧A)", "Annotate page element (⌘⇧A)")}
            className="h-7 gap-1 rounded-r-none px-2 text-xs"
            onClick={() => (annotating ? handleCancelAnnotate() : void handleStartAnnotate())}
          >
            {pickMode === "region" ? (
              <SquareDashedMousePointer className="h-3.5 w-3.5" aria-hidden="true" />
            ) : (
              <Crosshair className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            <span>{annotating ? tx("取消标注", "Cancel") : tx("标注元素", "Annotate")}</span>
          </Button>
          <button
            type="button"
            disabled={!activeTabId}
            data-annotate-mode-toggle=""
            aria-label={
              pickMode === "element"
                ? tx("切换为框选区域模式", "Switch to region selection mode")
                : tx("切换为点选元素模式", "Switch to element selection mode")
            }
            title={
              pickMode === "element"
                ? tx("当前：点选元素（点击切换框选）", "Mode: Element (click for Region)")
                : tx("当前：框选区域（点击切换点选）", "Mode: Region (click for Element)")
            }
            onClick={() => setPickMode((m) => (m === "element" ? "region" : "element"))}
            className="h-7 border-l border-border/80 px-1.5 text-[10px] text-muted-foreground hover:text-foreground disabled:opacity-40"
          >
            {pickMode === "element" ? tx("点选", "Elem") : tx("框选", "Box")}
          </button>
        </div>

        {/* Annotations Drawer Toggle (collapsed by default) */}
        <Button
          type="button"
          size="sm"
          variant={annotationDrawerOpen ? "outline" : "ghost"}
          data-annotations-drawer-toggle=""
          className={cn("h-7 gap-1 px-2 text-xs", annotationDrawerOpen && "bg-primary/10 text-primary")}
          onClick={() => setAnnotationDrawerOpen((v) => !v)}
        >
          <MessageSquarePlus className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{tx("批注", "Notes")}</span>
          {openAnnotationCount > 0 && (
            <Badge
              variant="default"
              data-annotations-open-badge=""
              className="h-4 min-w-[16px] px-1 text-[10px] leading-none"
            >
              {openAnnotationCount}
            </Badge>
          )}
        </Button>

        {/* Auto-refresh on Worker fix toggle */}
        <Button
          type="button"
          size="sm"
          variant={autoRefreshOnFix ? "outline" : "ghost"}
          aria-pressed={autoRefreshOnFix}
          data-auto-refresh-toggle=""
          title={tx(
            "Worker 完成改动后自动防抖刷新当前预览（人工接管或标注时自动抑制）",
            "Auto-refresh preview after Worker completes edits (suppressed during human control or annotating)",
          )}
          className={cn("h-7 gap-1 px-2 text-xs", autoRefreshOnFix && "bg-primary/10 text-primary")}
          onClick={toggleAutoRefresh}
        >
          <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{tx("改完自动刷新", "Auto-refresh")}</span>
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
              "人工接管中：已暂停 Agent 对该标签页的自动写操作与自动刷新（只读快照不受影响）。",
              "Human control active: automated writes and auto-refresh are paused for this tab.",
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
            onClick={() => void reloadActiveTab(activeTab)}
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
          data-embedded-browser-notice=""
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

          {storedCookieDomains.length > 0 && (
            <div data-cookie-stored-list="" className="space-y-1 border-t border-border/70 pt-2">
              <div className="text-[11px] font-medium text-muted-foreground">
                {tx("已导入域名（仅元数据，不含值）", "Imported domains (metadata only)")}
              </div>
              <div className="flex flex-col gap-1">
                {storedCookieDomains.map((item) => (
                  <div
                    key={item.domain}
                    data-cookie-domain-row={item.domain}
                    className="flex items-center justify-between gap-2 rounded border border-border/60 bg-background px-2 py-1"
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <span className="truncate font-mono text-[11px] text-foreground">{item.domain}</span>
                      <Badge variant="secondary" className="text-[10px]">
                        {item.count}
                      </Badge>
                      {item.updated_at && (
                        <span className="truncate text-[10px] text-muted-foreground">
                          {item.updated_at}
                        </span>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={cookieBusy}
                        data-cookie-refresh={item.domain}
                        className="h-6 px-1.5 text-[11px]"
                        onClick={() => void importDomains([item.domain])}
                      >
                        <RefreshCw className="mr-1 h-3 w-3" aria-hidden="true" />
                        {tx("刷新", "Refresh")}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={cookieBusy}
                        data-cookie-clear={item.domain}
                        className="h-6 px-1.5 text-[11px] text-muted-foreground hover:text-destructive"
                        onClick={() => void handleClearCookieDomain(item.domain)}
                      >
                        <Trash2 className="mr-1 h-3 w-3" aria-hidden="true" />
                        {tx("清空", "Clear")}
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {/* Annotation Composer (displayed after picking an element/region in Desktop or Web mode) */}
      {annotationDraft && (
        <div className="shrink-0 border-b border-border bg-muted/20 p-2.5">
          <PageAnnotationComposer
            draft={annotationDraft}
            busy={composerBusy}
            onSaveOnly={(p) => handleSaveAnnotation(p, false)}
            onSaveAndSend={(p) => handleSaveAnnotation(p, true)}
            onCancel={() => setAnnotationDraft(null)}
          />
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
              <div className="relative inline-flex max-h-full max-w-full">
                <img
                  ref={webFrameImgRef}
                  src={frameSrc}
                  alt={activeTab?.title || activeTab?.url || tx("共享浏览器画面", "Shared browser frame")}
                  className="max-h-full max-w-full rounded border border-border object-contain shadow-sm"
                />
                <WebFrameAnnotationCanvas
                  active={annotating}
                  mode={pickMode}
                  imgRef={webFrameImgRef}
                  pageUrl={activeTab?.url || urlInput}
                  pageTitle={activeTab?.title || ""}
                  onPicked={(draft) => {
                    setAnnotating(false);
                    setAnnotationDraft(draft);
                  }}
                  onCancel={handleCancelAnnotate}
                />
              </div>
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

      {/* Collapsible Page Annotations Drawer (collapsed by default) */}
      <PageAnnotationDrawer
        open={annotationDrawerOpen}
        annotations={annotations}
        busyId={annotationBusyId}
        bulkBusy={annotationBulkBusy}
        onClose={() => setAnnotationDrawerOpen(false)}
        onInjectOne={handleInjectOneAnnotation}
        onInjectAllOpen={handleInjectAllOpen}
        onDismissOne={handleDismissAnnotation}
      />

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
