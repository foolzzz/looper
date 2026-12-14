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
});
