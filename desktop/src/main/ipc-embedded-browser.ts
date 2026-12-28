import fs from "node:fs";
import path from "node:path";
import type { IpcMain, WebContents } from "electron";
import {
  type ElementPickerMode,
  type EmbeddedBrowserCookieRecord,
  type EmbeddedBrowserManager,
  type EmbeddedBrowserOpenRequest,
  type EmbeddedBrowserSyncBoundsRequest,
  normalizeAllowedDomain,
} from "../core/embedded-browser-manager";

export interface RegisterEmbeddedBrowserIpcDeps {
  ipcMain: IpcMain;
  isAuthorizedWorkspaceSender: (sender: WebContents) => boolean;
  isLocalServer: () => boolean;
  getManager: () => EmbeddedBrowserManager | null;
  ensureManager: () => EmbeddedBrowserManager;
  resolveRuntimeRoot: () => string;
}

const LOCAL_ONLY_ERR = "Embedded browser is only available on the Local Looper server";

export function registerEmbeddedBrowserIpc(deps: RegisterEmbeddedBrowserIpcDeps): void {
  const { ipcMain, isAuthorizedWorkspaceSender, isLocalServer, getManager, ensureManager, resolveRuntimeRoot } = deps;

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
}
