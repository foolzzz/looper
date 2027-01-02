import fs from "node:fs";
import path from "node:path";
import type { IpcMain, WebContents } from "electron";
import {
  type ElementPickerMode,
  type EmbeddedBrowserCookieRecord,
  type EmbeddedBrowserManager,
  type EmbeddedBrowserOpenRequest,
  type EmbeddedBrowserSyncBoundsRequest,
  type EmbeddedBrowserTabSummary,
  normalizeAllowedDomain,
} from "../core/embedded-browser-manager";
import type { ServerAuthParams } from "../core/local-auth";
import {
  type RemotePortForwardInfo,
  type RemotePortForwardListInput,
  listRemotePortForwards,
  startRemotePortForward,
  stopRemotePortForward,
} from "./ipc-workbench";

export interface EmbeddedBrowserOpenRemotePreviewRequest {
  worktreeKey: string;
  hostId: string;
  remotePort: number;
  taskId?: string | null;
  sessionKey?: string;
  profileId?: string;
  remoteHostLabel?: string;
}

export interface EmbeddedBrowserOpenRemotePreviewResult {
  ok: boolean;
  supported: boolean;
  enabled: boolean;
  tab?: EmbeddedBrowserTabSummary;
  forward?: RemotePortForwardInfo;
  error?: string;
  errorCode?: string;
  reason?: string;
}

export interface RegisterEmbeddedBrowserIpcDeps {
  ipcMain: Pick<IpcMain, "handle">;
  isAuthorizedWorkspaceSender: (sender: WebContents) => boolean;
  isLocalServer: () => boolean;
  getManager: () => EmbeddedBrowserManager | null;
  ensureManager: () => EmbeddedBrowserManager;
  resolveRuntimeRoot: () => string;
  getActiveServerAuthParams?: () => Promise<ServerAuthParams>;
}

const LOCAL_ONLY_ERR = "Embedded browser is only available on the Local Looper server";

export function registerEmbeddedBrowserIpc(deps: RegisterEmbeddedBrowserIpcDeps): void {
  const {
    ipcMain,
    isAuthorizedWorkspaceSender,
    isLocalServer,
    getManager,
    ensureManager,
    resolveRuntimeRoot,
    getActiveServerAuthParams,
  } = deps;

  const isAllowed = (sender: WebContents): boolean =>
    isAuthorizedWorkspaceSender(sender) && isLocalServer();

  ipcMain.handle("looper-desktop:browser-list-tabs", (event, worktreeKey?: string) => {
    if (!isAllowed(event.sender)) return [];
    const manager = getManager();
    if (!manager) return [];
    return manager.listTabs(typeof worktreeKey === "string" ? worktreeKey : undefined);
  });

  ipcMain.handle(
    "looper-desktop:browser-open-tab",
    async (event, req: EmbeddedBrowserOpenRequest) => {
      if (!isAllowed(event.sender)) {
        return { ok: false, error: LOCAL_ONLY_ERR };
      }
      return ensureManager().openTab(req);
    },
  );

  ipcMain.handle("looper-desktop:browser-close-tab", (event, tabId: string) => {
    if (!isAllowed(event.sender)) {
      return { ok: false, error: LOCAL_ONLY_ERR };
    }
    const manager = getManager();
    if (!manager) return { ok: false, error: "No active embedded browser tabs" };
    return manager.closeTab(tabId);
  });

  ipcMain.handle(
    "looper-desktop:browser-navigate",
    async (event, tabId: string, url: string) => {
      if (!isAllowed(event.sender)) {
        return { ok: false, error: LOCAL_ONLY_ERR };
      }
      const manager = getManager();
      if (!manager) return { ok: false, error: "No active embedded browser tabs" };
      return manager.navigate(tabId, url);
    },
  );

  ipcMain.handle("looper-desktop:browser-reload-tab", (event, tabId: string) => {
    if (!isAllowed(event.sender)) {
      return { ok: false, error: LOCAL_ONLY_ERR };
    }
    const manager = getManager();
    if (!manager) return { ok: false, error: "No active embedded browser tabs" };
    return manager.reloadTab(tabId);
  });

  ipcMain.handle(
    "looper-desktop:browser-sync-bounds",
    (event, req: EmbeddedBrowserSyncBoundsRequest) => {
      if (!isAllowed(event.sender)) return { ok: false };
      const manager = getManager();
      if (!manager) return { ok: false };
      return manager.syncBounds(req);
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-set-human-control",
    (event, tabId: string, active: boolean) => {
      if (!isAllowed(event.sender)) return { ok: false };
      const manager = getManager();
      if (!manager) return { ok: false };
      return manager.setHumanControl(tabId, Boolean(active));
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-import-chrome-cookies",
    async (
      event,
      req: { profileId: string; allowedDomains: string[]; chromeProfile?: string },
    ) => {
      if (!isAllowed(event.sender)) {
        return { ok: false, error: "Chrome cookie import is only available on the Local Looper server" };
      }
      try {
        const normalizedDomains = (Array.isArray(req?.allowedDomains) ? req.allowedDomains : []).map((d) =>
          normalizeAllowedDomain(String(d)),
        );
        if (normalizedDomains.length === 0) {
          return { ok: false, error: "allowedDomains must contain at least one explicit domain" };
        }
        const runtimeRoot = resolveRuntimeRoot();
        const cookiesDir = path.join(runtimeRoot, "browser", "cookies");
        const collected: EmbeddedBrowserCookieRecord[] = [];
        for (const domain of normalizedDomains) {
          const cookieFile = path.join(cookiesDir, `${domain}.json`);
          if (!fs.existsSync(cookieFile)) continue;
          const raw = JSON.parse(fs.readFileSync(cookieFile, "utf-8")) as {
            cookies?: EmbeddedBrowserCookieRecord[];
          };
          if (Array.isArray(raw.cookies)) {
            collected.push(...raw.cookies);
          }
        }
        const injected = await ensureManager().injectDomainCookies(
          req.profileId || "default",
          normalizedDomains,
          collected,
        );
        return { ok: injected.ok, domains: injected.domains };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-clear-domain-cookies",
    async (event, profileId: string, domain: string) => {
      if (!isAllowed(event.sender)) {
        return { ok: false, error: LOCAL_ONLY_ERR };
      }
      try {
        return await ensureManager().clearDomainCookies(profileId || "default", String(domain || ""));
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-start-element-picker",
    async (event, tabId: string, mode: ElementPickerMode = "element") => {
      if (!isAllowed(event.sender)) {
        return { ok: false, error: LOCAL_ONLY_ERR };
      }
      const manager = getManager();
      if (!manager) return { ok: false, error: "No active embedded browser tabs" };
      return manager.startElementPicker(tabId, mode);
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-cancel-element-picker",
    async (event, tabId: string) => {
      if (!isAllowed(event.sender)) {
        return { ok: false };
      }
      const manager = getManager();
      if (!manager) return { ok: false };
      return manager.cancelElementPicker(tabId);
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-open-remote-preview",
    async (
      event,
      req: EmbeddedBrowserOpenRemotePreviewRequest,
    ): Promise<EmbeddedBrowserOpenRemotePreviewResult> => {
      if (!isAllowed(event.sender)) {
        return {
          ok: false,
          supported: true,
          enabled: false,
          error: LOCAL_ONLY_ERR,
          errorCode: "LOCAL_ONLY",
        };
      }
      if (!getActiveServerAuthParams) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          error: "Server authentication provider is not configured",
          errorCode: "UNAVAILABLE",
        };
      }
      const worktreeKey = typeof req?.worktreeKey === "string" ? req.worktreeKey.trim() : "";
      if (!worktreeKey) {
        return {
          ok: false,
          supported: true,
          enabled: true,
          error: "worktreeKey is required",
          errorCode: "INVALID",
        };
      }

      let auth: ServerAuthParams;
      try {
        auth = await getActiveServerAuthParams();
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }

      const started = await startRemotePortForward(auth, {
        hostId: req.hostId,
        remotePort: req.remotePort,
        taskId: req.taskId ?? null,
        worktreeKey,
        remoteHostLabel: req.remoteHostLabel ?? null,
      });
      if (!started.ok || !started.forward) {
        return {
          ok: false,
          supported: started.supported,
          enabled: started.enabled,
          error: started.error || "Failed to start remote port forward",
          ...(started.errorCode ? { errorCode: started.errorCode } : {}),
          ...(started.reason ? { reason: started.reason } : {}),
        };
      }

      const forward = started.forward;
      let opened: { ok: boolean; tab?: EmbeddedBrowserTabSummary; error?: string };
      try {
        opened = await ensureManager().openTab({
          worktreeKey,
          sessionKey: req.sessionKey,
          profileId: req.profileId,
          url: forward.localUrl,
          remotePreview: {
            forwardId: forward.forwardId,
            hostId: forward.hostId,
            remotePort: forward.remotePort,
            ...(req.remoteHostLabel ? { remoteHostLabel: req.remoteHostLabel } : {}),
          },
        });
      } catch (err) {
        opened = {
          ok: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
      if (!opened.ok || !opened.tab) {
        // Fail closed: tear down the newly started SSH forward so no orphaned tunnel leaks.
        await stopRemotePortForward(auth, { forwardId: forward.forwardId }).catch(() => {});
        return {
          ok: false,
          supported: true,
          enabled: true,
          error: opened.error || "Failed to open embedded browser preview tab",
          errorCode: "BROWSER_OPEN_FAILED",
        };
      }

      return {
        ok: true,
        supported: true,
        enabled: true,
        tab: opened.tab,
        forward,
      };
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-stop-remote-preview",
    async (
      event,
      forwardId: string,
    ): Promise<{ ok: boolean; stopped: boolean; tabClosed: boolean; error?: string }> => {
      if (!isAllowed(event.sender)) {
        return { ok: false, stopped: false, tabClosed: false, error: LOCAL_ONLY_ERR };
      }
      const cleanId = typeof forwardId === "string" ? forwardId.trim() : "";
      if (!cleanId) {
        return { ok: false, stopped: false, tabClosed: false, error: "forwardId is required" };
      }
      const manager = getManager();
      const existingTab = manager?.findTabByForwardId(cleanId) ?? null;
      let tabClosed = false;
      if (existingTab && manager) {
        // Explicit stop owns remote forward termination so closeTab does not fire a duplicate stop RPC.
        tabClosed = manager.closeTab(existingTab.tabId, {
          skipRemotePreviewTeardown: Boolean(getActiveServerAuthParams),
        }).ok;
      }
      if (!getActiveServerAuthParams) {
        return { ok: tabClosed, stopped: tabClosed, tabClosed };
      }
      try {
        const auth = await getActiveServerAuthParams();
        const stopped = await stopRemotePortForward(auth, { forwardId: cleanId });
        return {
          ok: stopped.ok,
          stopped: stopped.stopped,
          tabClosed,
          ...(stopped.error && !stopped.ok ? { error: stopped.error } : {}),
        };
      } catch (err) {
        return {
          ok: false,
          stopped: false,
          tabClosed,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "looper-desktop:browser-list-remote-previews",
    async (event, input?: RemotePortForwardListInput) => {
      if (!isAllowed(event.sender)) {
        return { ok: false, supported: true, enabled: false, forwards: [], error: LOCAL_ONLY_ERR };
      }
      if (!getActiveServerAuthParams) {
        return { ok: false, supported: false, enabled: false, forwards: [] };
      }
      try {
        const auth = await getActiveServerAuthParams();
        return await listRemotePortForwards(auth, input);
      } catch (err) {
        return {
          ok: false,
          supported: false,
          enabled: false,
          forwards: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
}
