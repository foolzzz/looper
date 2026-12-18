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

export interface DesktopServiceStatus {
  running: boolean;
  socket?: string;
  code?: string;
  holderSessionId?: string | null;
  accessibilityTrusted?: boolean;
  screenRecordingTrusted?: boolean;
  error?: string;
}

export interface DesktopServiceActionResult {
  ok: boolean;
  running: boolean;
  error?: string;
}

export interface PopOutWindowOptions {
  hash?: string;
  title?: string;
}

export interface PopOutWindowResult {
  ok: boolean;
  windowId?: number;
  error?: string;
}

export interface OpenPopoutPayload {
  key: string;
  routeHash: string;
  title?: string;
}

export interface OpenPopoutResult {
  ok: boolean;
  reused?: boolean;
  windowId?: number;
  error?: string;
}

export interface DesktopWorkspaceRealtimeEvent {
  type: string;
  event: string;
  id: string | null;
  data: Record<string, unknown>;
}

export interface DesktopPresenceSnapshot {
  idleSeconds: number;
  away: boolean;
  active: boolean;
}

export interface DesktopTerminalOpenOptions {
  key?: string;
  reuse?: boolean;
}

export interface DesktopTerminalOpenResult {
  ok: boolean;
  sessionId?: string;
  cwd?: string;
  reused?: boolean;
  buffer?: string;
  error?: string;
}

contextBridge.exposeInMainWorld("looperDesktop", {
  isDesktop: true as const,
  getContext: (): Promise<DesktopBridgeContext> =>
    ipcRenderer.invoke("looper-desktop:get-context"),
  getPresence: (): Promise<DesktopPresenceSnapshot> =>
    ipcRenderer.invoke("looper-desktop:get-presence"),
  onPresenceChange: (
    callback: (snapshot: DesktopPresenceSnapshot) => void,
  ): (() => void) => {
    const listener = (_ev: unknown, snapshot: DesktopPresenceSnapshot) => callback(snapshot);
    ipcRenderer.on("looper-desktop:presence-changed", listener);
    return () => ipcRenderer.removeListener("looper-desktop:presence-changed", listener);
  },
  setStreamingActive: (active: boolean): Promise<void> =>
    ipcRenderer.invoke("looper-desktop:set-streaming-active", Boolean(active)),
  listApps: (): Promise<DesktopWorktreeApp[]> =>
    ipcRenderer.invoke("looper-desktop:list-apps"),
  openPath: (
    dirPath: string,
    appId?: string,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-desktop:open-path", dirPath, appId),
  setTheme: (preference: "dark" | "light" | "system"): Promise<void> =>
    ipcRenderer.invoke("looper-desktop:set-theme", preference),
  setLocale: (locale: "zh" | "en"): Promise<void> =>
    ipcRenderer.invoke("looper-desktop:set-locale", locale),
  popOutWindow: (options?: PopOutWindowOptions): Promise<PopOutWindowResult> =>
    ipcRenderer.invoke("looper-desktop:pop-out-window", options ?? {}),
  openPopout: (payload: OpenPopoutPayload): Promise<OpenPopoutResult> =>
    ipcRenderer.invoke("looper-desktop:open-popout", payload),
  onRealtimeEvent: (
    callback: (payload: DesktopWorkspaceRealtimeEvent) => void,
  ): (() => void) => {
    const listener = (_ev: unknown, payload: DesktopWorkspaceRealtimeEvent) => callback(payload);
    ipcRenderer.on("looper-desktop:realtime-event", listener);
    return () => ipcRenderer.removeListener("looper-desktop:realtime-event", listener);
  },
  desktopService: {
    status: (): Promise<DesktopServiceStatus> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-status"),
    start: (): Promise<DesktopServiceActionResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-start"),
    stop: (): Promise<DesktopServiceActionResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-stop"),
  },
  terminal: {
    open: (cwd: string, options?: DesktopTerminalOpenOptions): Promise<DesktopTerminalOpenResult> =>
      ipcRenderer.invoke("looper-desktop:terminal-open", cwd, options),
    write: (sessionId: string, data: string): Promise<boolean> =>
      ipcRenderer.invoke("looper-desktop:terminal-write", sessionId, data),
    resize: (sessionId: string, cols: number, rows: number): Promise<boolean> =>
      ipcRenderer.invoke("looper-desktop:terminal-resize", sessionId, cols, rows),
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
