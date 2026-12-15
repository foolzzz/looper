import { contextBridge, ipcRenderer } from "electron";

export interface DesktopBridgeContext {
  isDesktop: true;
  isLocalServer: boolean;
  serverId: string;
  serverName: string;
}

export interface DesktopWorktreeApp {
  id: string;
  label: string;
}

contextBridge.exposeInMainWorld("looperDesktop", {
  isDesktop: true as const,
  getContext: (): Promise<DesktopBridgeContext> =>
    ipcRenderer.invoke("looper-desktop:get-context"),
  listApps: (): Promise<DesktopWorktreeApp[]> =>
    ipcRenderer.invoke("looper-desktop:list-apps"),
  openPath: (
    dirPath: string,
    appId?: string,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-desktop:open-path", dirPath, appId),
  setTheme: (preference: "dark" | "light" | "system"): Promise<void> =>
    ipcRenderer.invoke("looper-desktop:set-theme", preference),
  terminal: {
    open: (cwd: string): Promise<{ ok: boolean; sessionId?: string; cwd?: string; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:terminal-open", cwd),
    write: (sessionId: string, data: string): Promise<boolean> =>
      ipcRenderer.invoke("looper-desktop:terminal-write", sessionId, data),
    close: (sessionId: string): Promise<boolean> =>
      ipcRenderer.invoke("looper-desktop:terminal-close", sessionId),
    onData: (cb: (event: { sessionId: string; data: string }) => void): (() => void) => {
      const listener = (_ev: unknown, payload: { sessionId: string; data: string }) => cb(payload);
      ipcRenderer.on("looper-desktop:terminal-data", listener);
      return () => ipcRenderer.removeListener("looper-desktop:terminal-data", listener);
    },
    onExit: (cb: (event: { sessionId: string; code: number | null }) => void): (() => void) => {
      const listener = (_ev: unknown, payload: { sessionId: string; code: number | null }) => cb(payload);
      ipcRenderer.on("looper-desktop:terminal-exit", listener);
      return () => ipcRenderer.removeListener("looper-desktop:terminal-exit", listener);
    },
  },
});
