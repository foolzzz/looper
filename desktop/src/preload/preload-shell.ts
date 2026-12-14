import { contextBridge, ipcRenderer } from "electron";

export interface ShellStatePayload {
  resolvedTheme: "dark" | "light";
  themePreference: "dark" | "light" | "system";
  activeServer: {
    id: string;
    kind: "local" | "remote";
    name: string;
    url: string;
    authMode: string;
  };
  servers: Array<{
    id: string;
    kind: "local" | "remote";
    name: string;
    url: string;
  }>;
  summary: {
    reachable: boolean;
    version: string | null;
    runningTasks: number;
    attentionTasks: number;
    readyTasks: number;
    managerBusy: boolean;
    poolProviders: Array<{
      providerId: string;
      activeCount: number;
      exhaustedCount: number;
      totalCount: number;
      highestUtilizationPct: number | null;
    }>;
    error?: string;
  };
}

contextBridge.exposeInMainWorld("looperShell", {
  getState: (): Promise<ShellStatePayload> => ipcRenderer.invoke("looper-shell:get-state"),
  openServerMenu: (x: number, y: number): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-server-menu", x, y),
  openServiceMenu: (x: number, y: number): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-service-menu", x, y),
  openPairDialog: (): Promise<void> => ipcRenderer.invoke("looper-shell:open-pair-dialog"),
  openQuickAsk: (): Promise<void> => ipcRenderer.invoke("looper-shell:open-quick-ask"),
  reloadWorkspace: (): Promise<void> => ipcRenderer.invoke("looper-shell:reload-workspace"),
  retryLocalAttach: (): Promise<void> => ipcRenderer.invoke("looper-shell:retry-local-attach"),
  startLocalService: (): Promise<{ ok: boolean; stdout: string; stderr: string }> =>
    ipcRenderer.invoke("looper-shell:service-action", "start"),
  openServeLog: (): Promise<void> => ipcRenderer.invoke("looper-shell:open-serve-log"),
  submitPairUri: (uri: string): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-shell:pair-uri", uri),
  addManualServer: (input: {
    name: string;
    url: string;
    certSha256?: string;
  }): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-shell:add-manual-server", input),
  submitQuickAsk: (
    text: string,
    openMainAfter: boolean,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-send", text, openMainAfter),
  closeQuickAsk: (): Promise<void> => ipcRenderer.invoke("looper-shell:close-quick-ask"),
  closePairDialog: (): Promise<void> => ipcRenderer.invoke("looper-shell:close-pair-dialog"),
  onStateChanged: (callback: (payload: ShellStatePayload) => void): (() => void) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: ShellStatePayload) => {
      callback(payload);
    };
    ipcRenderer.on("looper-shell:state", listener);
    return () => ipcRenderer.removeListener("looper-shell:state", listener);
  },
});
