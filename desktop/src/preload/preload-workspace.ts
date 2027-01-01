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

export interface DesktopDoctorCheck {
  id: string;
  status: string;
  ok: boolean;
  detail: string;
  remediation?: string | null;
  latencyMs?: number;
  state?: string;
  holderSessionId?: string | null;
  trusted?: boolean | null;
  identifier?: string | null;
  authority?: string | null;
  running?: boolean;
  pid?: number | null;
}

export interface DesktopDoctorReport {
  ok: boolean;
  label?: string;
  platform?: string;
  socket?: string;
  plistPath?: string;
  checks: DesktopDoctorCheck[];
  remediation: string[];
  error?: string;
}

export interface DesktopAgentActionResult {
  ok: boolean;
  installed?: boolean;
  loaded?: boolean;
  restarted?: boolean;
  ready?: boolean;
  plistPath?: string;
  error?: string;
}

export interface DesktopPermissionRequestResult {
  ok: boolean;
  prompted?: boolean;
  method?: string;
  accessibilityTrusted?: boolean;
  screenRecordingTrusted?: boolean;
  bundleId?: string;
  error?: string;
}

export type DesktopSystemSettingsPane = "accessibility" | "screen_recording";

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

export type WorkbenchPaneId = "chat" | "diff" | "terminal" | "browser";
export type TaskInspectorTab = "workers" | "trace" | "collab";
export type DashboardViewMode = "board" | "list";

export interface WorkbenchFocusPanePayload {
  pane: WorkbenchPaneId;
  toggle?: boolean;
}

export interface WorkbenchJumpToDiffPayload {
  worktreeKey: string;
  dispatchId?: string | null;
  filePath?: string | null;
  routeHash?: string | null;
}

export interface WorkbenchOpenDashboardPayload {
  view?: DashboardViewMode | null;
  filter?: string | null;
  projectId?: string | null;
  botId?: string | null;
  search?: string | null;
  toggle?: boolean;
  routeHash: string;
}

export interface WorkbenchOpenTaskDetailPayload {
  taskId: string;
  pane?: WorkbenchPaneId | null;
  inspector?: TaskInspectorTab | null;
  worktreeKey?: string | null;
  dispatchId?: string | null;
  filePath?: string | null;
  routeHash: string;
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

export interface DesktopRemoteTerminalOpenOptions {
  sshHost: string;
  remoteWorkdir: string;
  key?: string;
  reuse?: boolean;
  allowedSshHosts?: string[];
}

export interface DesktopTerminalOpenResult {
  ok: boolean;
  sessionId?: string;
  cwd?: string;
  remoteHost?: string;
  reused?: boolean;
  buffer?: string;
  error?: string;
}

export interface EmbeddedBrowserRemotePreviewMeta {
  forwardId: string;
  hostId: string;
  remoteHostLabel?: string;
  remotePort: number;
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
  remotePreview?: EmbeddedBrowserRemotePreviewMeta;
}

export type EmbeddedBrowserTabEvent =
  | { type: "tab-opened"; tab: EmbeddedBrowserTabSummary }
  | {
      type: "tab-closed";
      tabId: string;
      worktreeKey: string;
      remotePreview?: EmbeddedBrowserRemotePreviewMeta;
    }
  | { type: "navigated"; tabId: string; url: string; title: string }
  | { type: "human-control-changed"; tabId: string; active: boolean }
  | { type: "crashed"; tabId: string; reason: string }
  | { type: "cookies-updated"; profileId: string; domains: string[] };

export interface RemotePortForwardInfo {
  forwardId: string;
  hostId: string;
  remotePort: number;
  localPort: number | null;
  localUrl: string;
  taskId?: string | null;
  worktreeKey?: string | null;
  healthy?: boolean;
}

export interface PickedPageElement {
  selectionMode: "element" | "region";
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
    remotePreview?: EmbeddedBrowserRemotePreviewMeta;
  }): Promise<{ ok: boolean; tab?: EmbeddedBrowserTabSummary; error?: string }>;
  openRemotePreview(req: {
    worktreeKey: string;
    hostId: string;
    remotePort: number;
    taskId?: string | null;
    sessionKey?: string;
    profileId?: string;
    remoteHostLabel?: string;
  }): Promise<{
    ok: boolean;
    supported: boolean;
    enabled: boolean;
    tab?: EmbeddedBrowserTabSummary;
    forward?: RemotePortForwardInfo;
    error?: string;
    errorCode?: string;
    reason?: string;
  }>;
  stopRemotePreview(
    forwardId: string,
  ): Promise<{ ok: boolean; stopped: boolean; tabClosed: boolean; error?: string }>;
  listRemotePreviews(input?: {
    hostId?: string | null;
    taskId?: string | null;
    worktreeKey?: string | null;
  }): Promise<{
    ok: boolean;
    supported: boolean;
    enabled: boolean;
    forwards: RemotePortForwardInfo[];
    error?: string;
    errorCode?: string;
    reason?: string;
  }>;
  closeTab(tabId: string): Promise<{ ok: boolean; error?: string }>;
  navigate(tabId: string, url: string): Promise<{ ok: boolean; url?: string; error?: string }>;
  reloadTab(tabId: string): Promise<{ ok: boolean; error?: string }>;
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
  clearDomainCookies(
    profileId: string,
    domain: string,
  ): Promise<{ ok: boolean; removedCount?: number; error?: string }>;
  startElementPicker(
    tabId: string,
    mode: "element" | "region",
  ): Promise<{ ok: boolean; picked?: PickedPageElement; error?: string }>;
  cancelElementPicker(tabId: string): Promise<{ ok: boolean }>;
  onTabEvent(cb: (ev: EmbeddedBrowserTabEvent) => void): () => void;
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
  onOpenCommandPalette: (callback: () => void): (() => void) => {
    const listener = () => callback();
    ipcRenderer.on("looper-workspace:open-command-palette", listener);
    return () => ipcRenderer.removeListener("looper-workspace:open-command-palette", listener);
  },
  onFocusPane: (callback: (payload: WorkbenchFocusPanePayload) => void): (() => void) => {
    const listener = (_ev: unknown, payload: WorkbenchFocusPanePayload) => callback(payload);
    ipcRenderer.on("looper-workspace:focus-pane", listener);
    return () => ipcRenderer.removeListener("looper-workspace:focus-pane", listener);
  },
  onJumpToWorktreeDiff: (
    callback: (payload: WorkbenchJumpToDiffPayload) => void,
  ): (() => void) => {
    const listener = (_ev: unknown, payload: WorkbenchJumpToDiffPayload) => callback(payload);
    ipcRenderer.on("looper-workspace:jump-to-diff", listener);
    return () => ipcRenderer.removeListener("looper-workspace:jump-to-diff", listener);
  },
  onOpenDashboard: (
    callback: (payload: WorkbenchOpenDashboardPayload) => void,
  ): (() => void) => {
    const listener = (_ev: unknown, payload: WorkbenchOpenDashboardPayload) => callback(payload);
    ipcRenderer.on("looper-workspace:open-dashboard", listener);
    return () => ipcRenderer.removeListener("looper-workspace:open-dashboard", listener);
  },
  onOpenTaskDetail: (
    callback: (payload: WorkbenchOpenTaskDetailPayload) => void,
  ): (() => void) => {
    const listener = (_ev: unknown, payload: WorkbenchOpenTaskDetailPayload) => callback(payload);
    ipcRenderer.on("looper-workspace:open-task-detail", listener);
    return () => ipcRenderer.removeListener("looper-workspace:open-task-detail", listener);
  },
  desktopService: {
    status: (): Promise<DesktopServiceStatus> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-status"),
    start: (): Promise<DesktopServiceActionResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-start"),
    stop: (): Promise<DesktopServiceActionResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-stop"),
    doctor: (): Promise<DesktopDoctorReport> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-doctor"),
    installAgent: (): Promise<DesktopAgentActionResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-install-agent"),
    restart: (): Promise<DesktopAgentActionResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-restart"),
    requestPermissions: (): Promise<DesktopPermissionRequestResult> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-request-permissions"),
    openSystemSettings: (
      pane: DesktopSystemSettingsPane,
    ): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:desktop-service-open-system-settings", pane),
  },
  terminal: {
    open: (cwd: string, options?: DesktopTerminalOpenOptions): Promise<DesktopTerminalOpenResult> =>
      ipcRenderer.invoke("looper-desktop:terminal-open", cwd, options),
    openRemote: (options: DesktopRemoteTerminalOpenOptions): Promise<DesktopTerminalOpenResult> =>
      ipcRenderer.invoke("looper-desktop:terminal-open-remote", options),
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
  embeddedBrowser: {
    listTabs: (worktreeKey?: string): Promise<EmbeddedBrowserTabSummary[]> =>
      ipcRenderer.invoke("looper-desktop:browser-list-tabs", worktreeKey),
    openTab: (req: {
      worktreeKey: string;
      sessionKey?: string;
      profileId?: string;
      url: string;
      remotePreview?: EmbeddedBrowserRemotePreviewMeta;
    }): Promise<{ ok: boolean; tab?: EmbeddedBrowserTabSummary; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:browser-open-tab", req),
    openRemotePreview: (req: {
      worktreeKey: string;
      hostId: string;
      remotePort: number;
      taskId?: string | null;
      sessionKey?: string;
      profileId?: string;
      remoteHostLabel?: string;
    }) => ipcRenderer.invoke("looper-desktop:browser-open-remote-preview", req),
    stopRemotePreview: (forwardId: string) =>
      ipcRenderer.invoke("looper-desktop:browser-stop-remote-preview", forwardId),
    listRemotePreviews: (input?: {
      hostId?: string | null;
      taskId?: string | null;
      worktreeKey?: string | null;
    }) => ipcRenderer.invoke("looper-desktop:browser-list-remote-previews", input),
    closeTab: (tabId: string): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:browser-close-tab", tabId),
    navigate: (tabId: string, url: string): Promise<{ ok: boolean; url?: string; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:browser-navigate", tabId, url),
    reloadTab: (tabId: string): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:browser-reload-tab", tabId),
    syncBounds: (req: {
      tabId: string;
      bounds: { x: number; y: number; width: number; height: number };
      visible: boolean;
    }): Promise<{ ok: boolean }> =>
      ipcRenderer.invoke("looper-desktop:browser-sync-bounds", req),
    setHumanControl: (tabId: string, active: boolean): Promise<{ ok: boolean }> =>
      ipcRenderer.invoke("looper-desktop:browser-set-human-control", tabId, active),
    importChromeCookies: (req: {
      profileId: string;
      allowedDomains: string[];
      chromeProfile?: string;
    }): Promise<{
      ok: boolean;
      domains?: Array<{ domain: string; count: number; cookieNames: string[] }>;
      error?: string;
    }> => ipcRenderer.invoke("looper-desktop:browser-import-chrome-cookies", req),
    clearDomainCookies: (
      profileId: string,
      domain: string,
    ): Promise<{ ok: boolean; removedCount?: number; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:browser-clear-domain-cookies", profileId, domain),
    startElementPicker: (
      tabId: string,
      mode: "element" | "region",
    ): Promise<{ ok: boolean; picked?: PickedPageElement; error?: string }> =>
      ipcRenderer.invoke("looper-desktop:browser-start-element-picker", tabId, mode),
    cancelElementPicker: (tabId: string): Promise<{ ok: boolean }> =>
      ipcRenderer.invoke("looper-desktop:browser-cancel-element-picker", tabId),
    onTabEvent: (cb: (ev: EmbeddedBrowserTabEvent) => void): (() => void) => {
      const listener = (_ev: unknown, payload: EmbeddedBrowserTabEvent) => cb(payload);
      ipcRenderer.on("looper-desktop:browser-tab-event", listener);
      return () => ipcRenderer.removeListener("looper-desktop:browser-tab-event", listener);
    },
  } satisfies EmbeddedBrowserBridge,
});
