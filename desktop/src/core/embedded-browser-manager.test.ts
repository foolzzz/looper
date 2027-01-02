import { describe, expect, it, vi } from "vitest";
import {
  EmbeddedBrowserManager,
  type EmbeddedBrowserBounds,
  type EmbeddedBrowserHardenedWebPreferences,
  type EmbeddedBrowserRemotePreviewMeta,
  type EmbeddedBrowserTabEvent,
  type ManagedHostWindow,
  type ManagedPartitionSession,
  type ManagedWebContentsView,
  expandCropRect,
  normalizeAllowedDomain,
  partitionNameForProfile,
  sanitizeProfileId,
  validateLoopbackPreviewUrl,
  validateNavigationUrl,
} from "./embedded-browser-manager";

interface FakeViewRecord {
  prefs: EmbeddedBrowserHardenedWebPreferences;
  view: ManagedWebContentsView;
  boundsHistory: EmbeddedBrowserBounds[];
  visibleHistory: boolean[];
  loadedUrls: string[];
  reloads: number;
  closed: boolean;
  executedScripts: string[];
  capturedRects: Array<EmbeddedBrowserBounds | undefined>;
  nextPickerResult?: unknown;
  windowOpenHandler?: (details: { url: string }) => { action: "allow" | "deny" };
  listeners: Map<string, Array<(...args: unknown[]) => void>>;
  emit(event: string, ...args: unknown[]): void;
}

interface FakeSessionRecord {
  partitionName: string;
  session: ManagedPartitionSession;
  cookies: Array<{ url: string; name: string; value: string; domain?: string; path?: string }>;
  permissionHandler?: (
    wc: unknown,
    permission: string,
    cb: (granted: boolean) => void,
  ) => void;
}

function createHarness(options?: {
  allowedHosts?: string[];
  chromeHeightOffset?: number;
  onRemotePreviewTeardown?: (meta: EmbeddedBrowserRemotePreviewMeta, tabId: string) => void;
}) {
  const views: FakeViewRecord[] = [];
  const sessions = new Map<string, FakeSessionRecord>();
  const attachedViews = new Set<ManagedWebContentsView>();
  const events: EmbeddedBrowserTabEvent[] = [];

  const hostWindow: ManagedHostWindow = {
    isDestroyed: () => false,
    contentView: {
      addChildView: (v) => {
        attachedViews.add(v);
      },
      removeChildView: (v) => {
        attachedViews.delete(v);
      },
    },
  };

  const getSessionForPartition = (partitionName: string): ManagedPartitionSession => {
    let rec = sessions.get(partitionName);
    if (!rec) {
      const cookies: FakeSessionRecord["cookies"] = [];
      const session: ManagedPartitionSession = {
        cookies: {
          set: async (details) => {
            cookies.push({
              url: details.url,
              name: details.name,
              value: details.value,
              domain: details.domain,
              path: details.path,
            });
          },
          get: async (filter) =>
            cookies
              .filter((c) => {
                if (!filter.domain) return true;
                const host = (c.domain ?? new URL(c.url).hostname).replace(/^\./, "");
                return host === filter.domain;
              })
              .map((c) => ({ name: c.name, domain: c.domain ?? new URL(c.url).hostname, path: c.path })),
          remove: async (_url, name) => {
            const idx = cookies.findIndex((c) => c.name === name);
            if (idx >= 0) cookies.splice(idx, 1);
          },
        },
        setPermissionRequestHandler: (handler) => {
          rec!.permissionHandler = handler;
        },
      };
      rec = { partitionName, session, cookies };
      sessions.set(partitionName, rec);
    }
    return rec.session;
  };

  const manager = new EmbeddedBrowserManager({
    chromeHeightOffset: options?.chromeHeightOffset ?? 36,
    allowedHosts: options?.allowedHosts,
    getHostWindow: () => hostWindow,
    getSessionForPartition,
    onTabEvent: (ev) => events.push(ev),
    onRemotePreviewTeardown: options?.onRemotePreviewTeardown,
    createView: (prefs) => {
      const listeners = new Map<string, Array<(...args: unknown[]) => void>>();
      const rec: FakeViewRecord = {
        prefs,
        boundsHistory: [],
        visibleHistory: [],
        loadedUrls: [],
        reloads: 0,
        closed: false,
        executedScripts: [],
        capturedRects: [],
        listeners,
        emit: (event, ...args) => {
          for (const fn of listeners.get(event) ?? []) fn(...args);
        },
        view: {
          setBounds: (b) => rec.boundsHistory.push(b),
          setVisible: (v) => rec.visibleHistory.push(v),
          webContents: {
            isDestroyed: () => rec.closed,
            close: () => {
              rec.closed = true;
            },
            loadURL: async (url) => {
              rec.loadedUrls.push(url);
            },
            reload: () => {
              rec.reloads += 1;
            },
            getURL: () => rec.loadedUrls[rec.loadedUrls.length - 1] ?? "",
            getTitle: () => "Example Page",
            setWindowOpenHandler: (handler) => {
              rec.windowOpenHandler = handler;
            },
            on: (event, listener) => {
              const list = listeners.get(event) ?? [];
              list.push(listener);
              listeners.set(event, list);
            },
            executeJavaScript: async <T = unknown>(code: string) => {
              rec.executedScripts.push(code);
              if (code.includes("new Promise") && code.includes("__looper_element_picker_host__")) {
                return rec.nextPickerResult as T;
              }
              return true as T;
            },
            capturePage: async (rect) => {
              rec.capturedRects.push(rect);
              return { toDataURL: () => "data:image/png;base64,iVBORw0KGgo=" };
            },
          },
        },
      };
      views.push(rec);
      return rec.view;
    },
  });

  return { manager, views, sessions, attachedViews, events };
}

describe("EmbeddedBrowserManager", () => {
  it("isolates partitions per profile and enforces hardened sandbox webPreferences", async () => {
    const { manager, views, sessions } = createHarness();

    const t1 = await manager.openTab({
      worktreeKey: "wt-1",
      profileId: "default",
      url: "https://app.example.test/home",
    });
    const t2 = await manager.openTab({
      worktreeKey: "wt-1",
      profileId: "staging",
      url: "http://localhost:3000/dashboard",
    });

    expect(t1.ok).toBe(true);
    expect(t2.ok).toBe(true);
    expect(t1.tab?.partitionName).toBe("persist:looper-browser-default");
    expect(t2.tab?.partitionName).toBe("persist:looper-browser-staging");
    expect(t1.tab?.partitionName).not.toBe(t2.tab?.partitionName);
    expect(t1.tab?.partitionName).not.toContain("persist:looper-local");

    for (const rec of views) {
      expect(rec.prefs.contextIsolation).toBe(true);
      expect(rec.prefs.nodeIntegration).toBe(false);
      expect(rec.prefs.sandbox).toBe(true);
      expect(rec.prefs.webSecurity).toBe(true);
      expect(rec.prefs.allowRunningInsecureContent).toBe(false);
      expect("preload" in rec.prefs).toBe(false);
    }

    // Verify camera/geolocation/notifications permissions are denied by default.
    const defaultSession = sessions.get("persist:looper-browser-default")!;
    let granted = true;
    defaultSession.permissionHandler?.(null, "camera", (ok) => {
      granted = ok;
    });
    expect(granted).toBe(false);
  });

  it("blocks dangerous schemes in navigation and setWindowOpenHandler while opening valid child tabs", async () => {
    const { manager, views } = createHarness();

    expect(validateNavigationUrl("file:///etc/passwd").ok).toBe(false);
    expect(validateNavigationUrl("javascript:alert(1)").ok).toBe(false);
    expect(validateNavigationUrl("chrome://settings").ok).toBe(false);
    expect(validateNavigationUrl("http://evil.example.test").ok).toBe(false);
    expect(validateNavigationUrl("http://127.0.0.1:8080/health").ok).toBe(true);

    const res = await manager.openTab({
      worktreeKey: "wt-2",
      url: "https://docs.example.test",
    });
    expect(res.ok).toBe(true);

    const handler = views[0].windowOpenHandler!;
    expect(handler({ url: "javascript:alert(1)" })).toEqual({ action: "deny" });
    expect(manager.listTabs("wt-2")).toHaveLength(1);

    // Valid https link opens as a controlled child tab in the same worktree/profile while denying native popup.
    expect(handler({ url: "https://docs.example.test/guide" })).toEqual({ action: "deny" });
    await Promise.resolve();
    expect(manager.listTabs("wt-2")).toHaveLength(2);
  });

  it("syncs bounds with CHROME_HEIGHT offset and switches visibility cleanly", async () => {
    const { manager, views, attachedViews } = createHarness({ chromeHeightOffset: 36 });
    const t1 = await manager.openTab({ worktreeKey: "wt-1", url: "https://a.example.test" });
    const t2 = await manager.openTab({ worktreeKey: "wt-1", url: "https://b.example.test" });

    manager.syncBounds({
      tabId: t1.tab!.tabId,
      bounds: { x: 420, y: 80, width: 600, height: 500 },
      visible: true,
    });
    expect(attachedViews.has(views[0].view)).toBe(true);
    expect(views[0].boundsHistory[0]).toEqual({ x: 420, y: 116, width: 600, height: 500 });

    // Showing tab 2 automatically detaches tab 1 from the host slot.
    manager.syncBounds({
      tabId: t2.tab!.tabId,
      bounds: { x: 420, y: 80, width: 600, height: 500 },
      visible: true,
    });
    expect(attachedViews.has(views[0].view)).toBe(false);
    expect(attachedViews.has(views[1].view)).toBe(true);

    manager.hideAll();
    expect(attachedViews.size).toBe(0);
  });

  it("detects human takeover on user input, allows handback, and isolates renderer crashes", async () => {
    const { manager, views, events } = createHarness();
    const res = await manager.openTab({ worktreeKey: "wt-3", url: "https://app.example.test" });
    const tabId = res.tab!.tabId;

    views[0].emit("before-input-event", {}, { type: "mouseDown" });
    expect(manager.listTabs("wt-3")[0].humanControl).toBe(true);
    expect(events.some((e) => e.type === "human-control-changed" && e.active)).toBe(true);

    manager.setHumanControl(tabId, false);
    expect(manager.listTabs("wt-3")[0].humanControl).toBe(false);

    views[0].emit("render-process-gone", {}, { reason: "crashed" });
    expect(manager.listTabs("wt-3")[0].crashed).toBe(true);
    expect(events.some((e) => e.type === "crashed" && e.tabId === tabId)).toBe(true);

    manager.reloadTab(tabId);
    expect(views[0].reloads).toBe(1);
    expect(manager.listTabs("wt-3")[0].crashed).toBe(false);
  });

  it("enforces domain allowlist on cookie injection with 100% cross-profile and cross-site isolation", async () => {
    const { manager, sessions } = createHarness();
    const secretVal = "top-secret-cookie-value-xyz";

    const result = await manager.injectDomainCookies("staging", ["app.example.test"], [
      { name: "sid", value: secretVal, domain: ".app.example.test", path: "/", secure: true, httpOnly: true },
      { name: "evil", value: "evil-val", domain: "other.example.test", path: "/", secure: true, httpOnly: true },
    ]);

    expect(result.ok).toBe(true);
    expect(result.skippedCount).toBe(1);
    expect(result.domains).toEqual([{ domain: "app.example.test", count: 1, cookieNames: ["sid"] }]);
    expect(JSON.stringify(result)).not.toContain(secretVal);

    const stagingSession = sessions.get("persist:looper-browser-staging")!;
    expect(stagingSession.cookies).toHaveLength(1);
    expect(stagingSession.cookies[0].name).toBe("sid");
    expect(sessions.has("persist:looper-browser-default")).toBe(false);

    const cleared = await manager.clearDomainCookies("staging", "app.example.test");
    expect(cleared).toEqual({ ok: true, removedCount: 1 });
    expect(stagingSession.cookies).toHaveLength(0);
  });

  it("validates profile IDs and rejects wildcard domains", () => {
    expect(sanitizeProfileId(undefined)).toBe("default");
    expect(partitionNameForProfile("Local_Dev-1")).toBe("persist:looper-browser-local_dev-1");
    expect(() => sanitizeProfileId("../bad")).toThrow();
    expect(() => normalizeAllowedDomain("*.example.test")).toThrow();
    expect(() => normalizeAllowedDomain("*")).toThrow();
  });

  it("picks page elements, expands crop rect by 24px within viewport, masks password inputs, and supports cancel", async () => {
    expect(
      expandCropRect({ x: 10, y: 12, width: 100, height: 40 }, 1280, 800, 24),
    ).toEqual({ x: 0, y: 0, width: 134, height: 76 });
    expect(
      expandCropRect({ x: 1200, y: 760, width: 70, height: 35 }, 1280, 800, 24),
    ).toEqual({ x: 1176, y: 736, width: 104, height: 64 });

    const { manager, views } = createHarness();
    const res = await manager.openTab({
      worktreeKey: "wt-pick",
      url: "http://localhost:3000/login",
    });
    const tabId = res.tab!.tabId;

    views[0].nextPickerResult = {
      selectionMode: "element",
      cssSelector: '[data-testid="submit-btn"]',
      axRole: "button",
      axName: "Sign in",
      elementTextExcerpt: "Sign in",
      viewportRect: { x: 100, y: 200, width: 120, height: 36 },
      viewportWidth: 1280,
      viewportHeight: 800,
      pageUrl: "http://localhost:3000/login",
      pageTitle: "Login",
      passwordRects: [{ x: 100, y: 185, width: 120, height: 24 }],
    };

    const picked = await manager.startElementPicker(tabId, "element");
    expect(picked.ok).toBe(true);
    expect(picked.picked?.cssSelector).toBe('[data-testid="submit-btn"]');
    expect(picked.picked?.axRole).toBe("button");
    expect(picked.picked?.axName).toBe("Sign in");
    expect(picked.picked?.cropDataUrl).toBe("data:image/png;base64,iVBORw0KGgo=");
    // Capture rect should be expanded by 24px around (100, 200, 120, 36).
    expect(views[0].capturedRects[0]).toEqual({ x: 76, y: 176, width: 168, height: 84 });
    // Password mask overlay was injected before capture and removed afterward.
    expect(views[0].executedScripts.some((s) => s.includes("__looper_pwd_mask_host__") && s.includes("background:#000"))).toBe(true);
    expect(views[0].executedScripts[views[0].executedScripts.length - 1]).toContain("__looper_pwd_mask_host__");
    expect(views[0].executedScripts[views[0].executedScripts.length - 1]).toContain("old.remove()");

    // Cancellation path (Esc / user cancel).
    views[0].nextPickerResult = null;
    const cancelled = await manager.startElementPicker(tabId, "region");
    expect(cancelled).toEqual({ ok: false, error: "cancelled" });

    // Explicit cancelElementPicker IPC.
    const cancelRes = await manager.cancelElementPicker(tabId);
    expect(cancelRes).toEqual({ ok: true });
    expect(views[0].executedScripts[views[0].executedScripts.length - 1]).toContain("__looperCancelElementPicker");

    // Unknown tab returns error.
    expect(await manager.startElementPicker("ebt_unknown", "element")).toEqual({
      ok: false,
      error: "Unknown tab: ebt_unknown",
    });
  });

  it("enforces loopback-only URLs for remote devbox port-forward previews and tears down on tab close and dispose", async () => {
    expect(validateLoopbackPreviewUrl("http://127.0.0.1:41234/app")).toMatchObject({
      ok: true,
      hostname: "127.0.0.1",
      port: 41234,
    });
    expect(validateLoopbackPreviewUrl("http://localhost:5173")).toMatchObject({
      ok: true,
      hostname: "localhost",
      port: 5173,
    });
    expect(validateLoopbackPreviewUrl("http://0.0.0.0:5173").ok).toBe(false);
    expect(validateLoopbackPreviewUrl("http://192.168.1.20:5173").ok).toBe(false);
    expect(validateLoopbackPreviewUrl("https://127.0.0.1:5173").ok).toBe(false);
    expect(validateLoopbackPreviewUrl("http://user:pass@127.0.0.1:5173").ok).toBe(false);

    const tornDown: Array<{ forwardId: string; tabId: string }> = [];
    const { manager, events } = createHarness({
      onRemotePreviewTeardown: (meta, tabId) => {
        tornDown.push({ forwardId: meta.forwardId, tabId });
      },
    });

    // Reject non-loopback URL when remotePreview metadata is attached.
    const badHost = await manager.openTab({
      worktreeKey: "wt-remote",
      url: "http://0.0.0.0:3000",
      remotePreview: { forwardId: "fwd-bad", hostId: "devbox-1", remotePort: 3000 },
    });
    expect(badHost.ok).toBe(false);

    // Reject privileged remotePort < 1024.
    const badPort = await manager.openTab({
      worktreeKey: "wt-remote",
      url: "http://127.0.0.1:41000",
      remotePreview: { forwardId: "fwd-bad-port", hostId: "devbox-1", remotePort: 80 },
    });
    expect(badPort.ok).toBe(false);

    // Open two valid remote preview tabs.
    const t1 = await manager.openTab({
      worktreeKey: "wt-remote",
      url: "http://127.0.0.1:41001",
      remotePreview: {
        forwardId: "fwd-1",
        hostId: "devbox-1",
        remoteHostLabel: "GPU Devbox",
        remotePort: 5173,
      },
    });
    expect(t1.ok).toBe(true);
    expect(t1.tab?.remotePreview).toEqual({
      forwardId: "fwd-1",
      hostId: "devbox-1",
      remoteHostLabel: "GPU Devbox",
      remotePort: 5173,
    });
    expect(manager.findTabByForwardId("fwd-1")?.tabId).toBe(t1.tab!.tabId);

    const t2 = await manager.openTab({
      worktreeKey: "wt-remote",
      url: "http://127.0.0.1:41002",
      remotePreview: { forwardId: "fwd-2", hostId: "devbox-1", remotePort: 3000 },
    });
    expect(t2.ok).toBe(true);

    // Closing tab 1 tears down fwd-1 and includes remotePreview in tab-closed event.
    expect(manager.closeTab(t1.tab!.tabId)).toEqual({ ok: true });
    expect(tornDown).toEqual([{ forwardId: "fwd-1", tabId: t1.tab!.tabId }]);
    const closedEvent = events.find((e) => e.type === "tab-closed" && e.tabId === t1.tab!.tabId);
    expect(closedEvent).toMatchObject({
      type: "tab-closed",
      tabId: t1.tab!.tabId,
      remotePreview: { forwardId: "fwd-1", hostId: "devbox-1", remotePort: 5173 },
    });

    // Disposing manager (window close / app quit) tears down remaining fwd-2 automatically.
    manager.dispose();
    expect(tornDown).toEqual([
      { forwardId: "fwd-1", tabId: t1.tab!.tabId },
      { forwardId: "fwd-2", tabId: t2.tab!.tabId },
    ]);
  });

  it("rolls back tab registration and closes view when initial loadURL fails", async () => {
    const closedViews: number[] = [];
    const teardownSpy = vi.fn();
    let seq = 0;
    const manager = new EmbeddedBrowserManager({
      getHostWindow: () => null,
      getSessionForPartition: () => ({
        setPermissionRequestHandler: vi.fn(),
        setPermissionCheckHandler: vi.fn(),
        webRequest: { onBeforeRequest: vi.fn() },
      }),
      createView: () => {
        const id = ++seq;
        let destroyed = false;
        return {
          setBounds: vi.fn(),
          webContents: {
            loadURL: vi.fn(async () => {
              throw new Error("ERR_CONNECTION_REFUSED");
            }),
            reload: vi.fn(),
            getURL: () => "",
            getTitle: () => "",
            executeJavaScript: vi.fn(async () => null),
            capturePage: vi.fn(async () => ({ toPNG: () => Buffer.alloc(0) })),
            setWindowOpenHandler: vi.fn(),
            on: vi.fn(),
            isDestroyed: () => destroyed,
            close: vi.fn(() => {
              destroyed = true;
              closedViews.push(id);
            }),
          },
        };
      },
      onRemotePreviewTeardown: teardownSpy,
    });

    const res = await manager.openTab({
      worktreeKey: "wt-fail",
      url: "http://127.0.0.1:41999",
      remotePreview: { forwardId: "fwd-fail", hostId: "devbox-1", remotePort: 5173 },
    });

    expect(res.ok).toBe(false);
    expect(res.error).toContain("ERR_CONNECTION_REFUSED");
    expect(manager.listTabs()).toHaveLength(0);
    expect(manager.findTabByForwardId("fwd-fail")).toBeNull();
    expect(closedViews).toEqual([1]);
    expect(teardownSpy).not.toHaveBeenCalled();
  });
});
