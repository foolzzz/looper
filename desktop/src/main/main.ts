import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import zlib from "node:zlib";
import {
  BaseWindow,
  BrowserWindow,
  Menu,
  Notification,
  Tray,
  WebContentsView,
  app,
  dialog,
  globalShortcut,
  ipcMain,
  nativeImage,
  nativeTheme,
  safeStorage,
  screen,
  session,
  shell,
} from "electron";
import {
  type ServerLiveSummary,
  discoverLocalServerUrl,
  fetchServerSummary,
  readOperatorToken,
  requestLocalSignInUrl,
  resolveRuntimeRoot,
  sendQuickAskMessage,
} from "../core/local-auth";
import {
  type LocalServiceAction,
  resolveServeLogPath,
  runLooperServiceAction,
} from "../core/local-service";
import {
  LOCAL_SERVER_ID,
  type LooperServerEntry,
  ServerStore,
  exchangePairingCode,
  parsePairingUri,
  selectReachableEndpoint,
} from "../core/server-store";
import { verifyPinnedOrSystemCert } from "../core/tls-pinning";
import {
  type WorktreeAppId,
  detectInstalledApps,
  openWorktreeInApp,
} from "../core/worktree-opener";
import { DesktopTerminalManager } from "../core/terminal-manager";
import { DesktopServiceManager } from "../core/desktop-service-manager";
import { checkForUpdates, isTrustedReleaseUrl } from "../core/update-checker";

const CHROME_HEIGHT = 36;
const POLL_INTERVAL_MS = 15_000;
const OFFLINE_RETRY_MS = 3_000;
const IS_SMOKE_TEST = process.argv.includes("--smoke-test");
const SCREENSHOT_DIR_INDEX = process.argv.indexOf("--capture-screenshots");
const SCREENSHOT_DIR =
  SCREENSHOT_DIR_INDEX >= 0 && process.argv[SCREENSHOT_DIR_INDEX + 1]
    ? path.resolve(process.argv[SCREENSHOT_DIR_INDEX + 1])
    : null;
const IS_HEADLESS_MODE = IS_SMOKE_TEST || Boolean(SCREENSHOT_DIR);

type ThemePreference = "dark" | "light" | "system";
type ResolvedTheme = "dark" | "light";

const SHELL_BG_DARK = "#161619";
const SHELL_BG_LIGHT = "#f3f3f0";
let themePreference: ThemePreference = "dark";

const SHELL_DIR = path.resolve(__dirname, "..", "shell");
const PRELOAD_SHELL = path.resolve(__dirname, "..", "preload", "preload-shell.js");
const PRELOAD_WORKSPACE = path.resolve(__dirname, "..", "preload", "preload-workspace.js");

let mainWindow: BaseWindow | null = null;
let chromeView: WebContentsView | null = null;
let workspaceView: WebContentsView | null = null;
let quickAskWindow: BrowserWindow | null = null;
let pairWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
let serverStore: ServerStore | null = null;
let isQuitting = false;
let isCheckingUpdates = false;
let pollTimer: NodeJS.Timeout | null = null;
let offlineRetryTimer: NodeJS.Timeout | null = null;
let lastAttentionCount = 0;
let pendingDeepLinkUri: string | null = null;
let activeWorkspacePartitionId: string | null = null;

const configuredPartitions = new Set<string>();
const activeServerTokens = new Map<string, string>();
const activeServerResolvedUrls = new Map<string, string>();

let latestSummary: ServerLiveSummary = {
  reachable: false,
  version: null,
  runningTasks: 0,
  attentionTasks: 0,
  readyTasks: 0,
  managerBusy: false,
  poolProviders: [],
};
const desktopServiceManager = new DesktopServiceManager();
let latestDesktopServiceRunning = false;

function crc32(buf: Buffer): number {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    c ^= buf[i];
    for (let k = 0; k < 8; k += 1) {
      c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
    }
  }
  return (c ^ 0xffffffff) >>> 0;
}

function pngChunk(type: string, data: Buffer): Buffer {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const tag = Buffer.from(type, "ascii");
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([tag, data])), 0);
  return Buffer.concat([len, tag, data, crc]);
}

/**
 * Generate a crisp 18x18 monochrome ring template PNG in memory for the macOS Menu Bar Tray.
 */
function createTrayTemplateIcon(): Electron.NativeImage {
  const size = 18;
  const rows: Buffer[] = [];
  const cx = (size - 1) / 2;
  const cy = (size - 1) / 2;
  for (let y = 0; y < size; y += 1) {
    const row = Buffer.alloc(1 + size * 4, 0);
    for (let x = 0; x < size; x += 1) {
      const dist = Math.hypot(x - cx, y - cy);
      // Clean double-loop ring silhouette (outer ring + inner dot)
      const inRing = dist >= 4.2 && dist <= 7.2;
      const inCenter = dist <= 1.8;
      if (inRing || inCenter) {
        const idx = 1 + x * 4;
        row[idx] = 0;
        row[idx + 1] = 0;
        row[idx + 2] = 0;
        row[idx + 3] = 255;
      }
    }
    rows.push(row);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  const idat = zlib.deflateSync(Buffer.concat(rows));
  const png = Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", idat),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
  const img = nativeImage.createFromBuffer(png, { scaleFactor: 1.0 });
  if (process.platform === "darwin") {
    img.setTemplateImage(true);
  }
  return img;
}

function encryptSecret(plaintext: string): string {
  if (safeStorage.isEncryptionAvailable()) {
    return safeStorage.encryptString(plaintext).toString("base64");
  }
  return Buffer.from(plaintext, "utf8").toString("base64");
}

function decryptSecret(encoded?: string | null): string | null {
  if (!encoded) return null;
  try {
    const buf = Buffer.from(encoded, "base64");
    if (safeStorage.isEncryptionAvailable()) {
      return safeStorage.decryptString(buf);
    }
    return buf.toString("utf8");
  } catch {
    return null;
  }
}

function getActiveServer(): LooperServerEntry {
  if (!serverStore) {
    throw new Error("ServerStore not initialized");
  }
  return serverStore.getActive();
}

function getEffectiveUrl(server: LooperServerEntry): string {
  if (server.kind === "local") {
    const discovered = discoverLocalServerUrl(resolveRuntimeRoot());
    if (server.url !== discovered && serverStore) {
      serverStore.setLocalUrl(discovered);
    }
    return discovered;
  }
  return activeServerResolvedUrls.get(server.id) || server.url;
}

function getBearerForServer(server: LooperServerEntry): string | null {
  if (server.kind === "local") {
    return readOperatorToken(resolveRuntimeRoot());
  }
  if (server.authMode === "device_token") {
    const cached = activeServerTokens.get(server.id);
    if (cached) return cached;
    const decrypted = decryptSecret(server.encryptedTokenB64);
    if (decrypted) {
      activeServerTokens.set(server.id, decrypted);
      return decrypted;
    }
  }
  return null;
}

function configureServerPartition(server: LooperServerEntry, targetUrl: string): Electron.Session {
  const partitionName = `persist:looper-${server.id}`;
  const partSession = session.fromPartition(partitionName);

  // Always update certificate verifier in case server pin changed.
  partSession.setCertificateVerifyProc((request, callback) => {
    const rawDer = request.certificate?.data
      ? pemOrRawToDer(request.certificate.data)
      : Buffer.alloc(0);
    const result = verifyPinnedOrSystemCert({
      pinnedSha256: server.certSha256,
      rawDer,
      chromiumVerificationResult: request.errorCode,
    });
    callback(result);
  });

  if (!configuredPartitions.has(partitionName)) {
    configuredPartitions.add(partitionName);
  }

  // Inject paired device bearer token strictly for same-origin /api/* calls.
  const origin = new URL(targetUrl).origin;
  const bearer = server.authMode === "device_token" ? getBearerForServer(server) : null;
  if (bearer) {
    partSession.webRequest.onBeforeSendHeaders(
      { urls: [`${origin}/api/*`] },
      (details, callback) => {
        const headers = { ...details.requestHeaders };
        const hasAuth = Object.keys(headers).some((k) => k.toLowerCase() === "authorization");
        if (!hasAuth) {
          headers.Authorization = `Bearer ${bearer}`;
        }
        callback({ requestHeaders: headers });
      },
    );
  } else {
    partSession.webRequest.onBeforeSendHeaders(null);
  }

  return partSession;
}

function pemOrRawToDer(pem: string): Buffer {
  const cleaned = pem
    .replace(/-----BEGIN CERTIFICATE-----/g, "")
    .replace(/-----END CERTIFICATE-----/g, "")
    .replace(/\s+/g, "");
  return Buffer.from(cleaned, "base64");
}

function getResolvedTheme(): ResolvedTheme {
  if (themePreference === "light" || themePreference === "dark") {
    return themePreference;
  }
  return nativeTheme.shouldUseDarkColors ? "dark" : "light";
}

function getShellBgColor(): string {
  return getResolvedTheme() === "light" ? SHELL_BG_LIGHT : SHELL_BG_DARK;
}

function loadThemePreference(filePath: string): ThemePreference {
  try {
    const raw = JSON.parse(fs.readFileSync(filePath, "utf8")) as { themePreference?: unknown };
    if (raw.themePreference === "light" || raw.themePreference === "dark" || raw.themePreference === "system") {
      return raw.themePreference;
    }
  } catch {
    // Default dark when unset.
  }
  return "dark";
}

function saveThemePreference(filePath: string, pref: ThemePreference): void {
  try {
    fs.mkdirSync(path.dirname(filePath), { recursive: true, mode: 0o700 });
    fs.writeFileSync(filePath, JSON.stringify({ themePreference: pref }, null, 2) + "\n", { mode: 0o600 });
  } catch {
    // Non-fatal in ephemeral smoke runs.
  }
}

function applyNativeTheme(pref: ThemePreference, persistPath?: string): void {
  themePreference = pref;
  nativeTheme.themeSource = pref;
  if (persistPath && !IS_HEADLESS_MODE) {
    saveThemePreference(persistPath, pref);
  }
  const bg = getShellBgColor();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBackgroundColor(bg);
  }
  if (pairWindow && !pairWindow.isDestroyed()) {
    pairWindow.setBackgroundColor(bg);
  }
  broadcastShellState();
}

function buildShellState() {
  const active = getActiveServer();
  const servers = serverStore!.list();
  return {
    resolvedTheme: getResolvedTheme(),
    themePreference,
    activeServer: {
      id: active.id,
      kind: active.kind,
      name: active.name,
      url: getEffectiveUrl(active),
      authMode: active.authMode,
    },
    servers: servers.map((s) => ({
      id: s.id,
      kind: s.kind,
      name: s.name,
      url: s.url,
    })),
    summary: latestSummary,
  };
}

function broadcastShellState(): void {
  if (!serverStore) return;
  const payload = buildShellState();
  if (chromeView && !chromeView.webContents.isDestroyed()) {
    chromeView.webContents.send("looper-shell:state", payload);
  }
  if (quickAskWindow && !quickAskWindow.isDestroyed()) {
    quickAskWindow.webContents.send("looper-shell:state", payload);
  }
  if (pairWindow && !pairWindow.isDestroyed()) {
    pairWindow.webContents.send("looper-shell:state", payload);
  }
  updateTrayMenu();
}

function layoutViews(): void {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const [width, height] = mainWindow.getContentSize();
  if (chromeView) {
    chromeView.setBounds({ x: 0, y: 0, width, height: CHROME_HEIGHT });
  }
  if (workspaceView) {
    workspaceView.setBounds({
      x: 0,
      y: CHROME_HEIGHT,
      width,
      height: Math.max(0, height - CHROME_HEIGHT),
    });
  }
}

function recreateWorkspaceViewForServer(server: LooperServerEntry, targetUrl: string): WebContentsView {
  if (!mainWindow) {
    throw new Error("Main window not created");
  }
  const partitionName = `persist:looper-${server.id}`;
  configureServerPartition(server, targetUrl);

  if (workspaceView && activeWorkspacePartitionId === partitionName) {
    return workspaceView;
  }

  if (workspaceView) {
    mainWindow.contentView.removeChildView(workspaceView);
    workspaceView.webContents.close();
    workspaceView = null;
  }

  const view = new WebContentsView({
    webPreferences: {
      partition: partitionName,
      preload: PRELOAD_WORKSPACE,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  view.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const parsed = new URL(url);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        void shell.openExternal(url);
      }
    } catch {
      // Ignore malformed URLs
    }
    return { action: "deny" };
  });

  workspaceView = view;
  activeWorkspacePartitionId = partitionName;
  mainWindow.contentView.addChildView(view);
  layoutViews();
  return view;
}

function clearOfflineRetry(): void {
  if (offlineRetryTimer) {
    clearTimeout(offlineRetryTimer);
    offlineRetryTimer = null;
  }
}

async function attachActiveServer(): Promise<{ loadedUrl: string; authenticated: boolean }> {
  clearOfflineRetry();
  const server = getActiveServer();
  let targetUrl = getEffectiveUrl(server);

  if (server.kind === "remote" && server.altUrl) {
    const selected = await selectReachableEndpoint({
      primaryUrl: server.url,
      altUrl: server.altUrl,
      pinnedSha256: server.certSha256,
      timeoutMs: 800,
    });
    targetUrl = selected.url;
    activeServerResolvedUrls.set(server.id, targetUrl);
  }

  const view = recreateWorkspaceViewForServer(server, targetUrl);

  if (server.kind === "local") {
    const token = readOperatorToken(resolveRuntimeRoot());
    if (token) {
      try {
        const signInUrl = await requestLocalSignInUrl(targetUrl, token);
        await view.webContents.loadURL(signInUrl);
        await pollSummaryNow();
        return { loadedUrl: view.webContents.getURL(), authenticated: true };
      } catch {
        // Check if server is unreachable vs token rejected.
        const summary = await fetchServerSummary({ baseUrl: targetUrl, bearerToken: token });
        latestSummary = summary;
        broadcastShellState();
        if (!summary.reachable) {
          await view.webContents.loadFile(path.join(SHELL_DIR, "offline.html"));
          if (!IS_HEADLESS_MODE) {
            offlineRetryTimer = setTimeout(() => {
              void attachActiveServer();
            }, OFFLINE_RETRY_MS);
          }
          return { loadedUrl: "offline://local", authenticated: false };
        }
      }
    }
    try {
      await view.webContents.loadURL(targetUrl);
      await pollSummaryNow();
      return { loadedUrl: view.webContents.getURL(), authenticated: false };
    } catch {
      await view.webContents.loadFile(path.join(SHELL_DIR, "offline.html"));
      if (!IS_HEADLESS_MODE) {
        offlineRetryTimer = setTimeout(() => {
          void attachActiveServer();
        }, OFFLINE_RETRY_MS);
      }
      return { loadedUrl: "offline://local", authenticated: false };
    }
  }

  await view.webContents.loadURL(targetUrl);
  await pollSummaryNow();
  return { loadedUrl: view.webContents.getURL(), authenticated: true };
}

async function getCookieHeaderForServer(server: LooperServerEntry, targetUrl: string): Promise<string | null> {
  try {
    const partSession = session.fromPartition(`persist:looper-${server.id}`);
    const cookies = await partSession.cookies.get({ url: targetUrl });
    if (cookies.length === 0) return null;
    return cookies.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch {
    return null;
  }
}

async function pollSummaryNow(): Promise<ServerLiveSummary> {
  const server = getActiveServer();
  const targetUrl = getEffectiveUrl(server);
  const bearer = getBearerForServer(server);
  const cookieHeader = bearer ? null : await getCookieHeaderForServer(server, targetUrl);
  const summary = await fetchServerSummary({
    baseUrl: targetUrl,
    bearerToken: bearer,
    cookieHeader,
    pinnedSha256: server.certSha256,
  });

  const previousAttention = lastAttentionCount;
  latestSummary = summary;
  lastAttentionCount = summary.reachable ? summary.attentionTasks : 0;

  if (!IS_HEADLESS_MODE && server.kind === "local") {
    try {
      const ds = await desktopServiceManager.status();
      latestDesktopServiceRunning = ds.running;
    } catch {
      latestDesktopServiceRunning = false;
    }
  }

  if (process.platform === "darwin" && app.dock) {
    app.dock.setBadge(summary.reachable && summary.attentionTasks > 0 ? String(summary.attentionTasks) : "");
  }

  if (
    !IS_HEADLESS_MODE &&
    summary.reachable &&
    summary.attentionTasks > previousAttention &&
    Notification.isSupported()
  ) {
    const diff = summary.attentionTasks - previousAttention;
    const notif = new Notification({
      title: `Looper · ${server.name}`,
      body:
        diff === 1
          ? `1 task needs your attention (${summary.attentionTasks} total).`
          : `${diff} tasks need your attention (${summary.attentionTasks} total).`,
    });
    notif.on("click", () => showAndFocusMainWindow());
    notif.show();
  }

  broadcastShellState();
  return summary;
}

function showAndFocusMainWindow(): void {
  if (!mainWindow || mainWindow.isDestroyed()) {
    createMainWindow();
  }
  if (!mainWindow) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function toggleMainWindow(): void {
  if (!mainWindow || mainWindow.isDestroyed()) {
    showAndFocusMainWindow();
    return;
  }
  if (mainWindow.isVisible() && mainWindow.isFocused()) {
    mainWindow.hide();
  } else {
    showAndFocusMainWindow();
  }
}

function openQuickAskWindow(): void {
  if (quickAskWindow && !quickAskWindow.isDestroyed()) {
    if (quickAskWindow.isVisible()) {
      quickAskWindow.hide();
      return;
    }
    quickAskWindow.show();
    quickAskWindow.focus();
    return;
  }

  const cursorPoint = screen.getCursorScreenPoint();
  const display = screen.getDisplayNearestPoint(cursorPoint);
  const width = 620;
  const height = 196;
  const x = Math.round(display.workArea.x + (display.workArea.width - width) / 2);
  const y = Math.round(display.workArea.y + display.workArea.height * 0.24);

  quickAskWindow = new BrowserWindow({
    width,
    height,
    x,
    y,
    frame: false,
    transparent: true,
    resizable: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    vibrancy: process.platform === "darwin" ? "under-window" : undefined,
    webPreferences: {
      preload: PRELOAD_SHELL,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  quickAskWindow.on("blur", () => {
    if (quickAskWindow && !quickAskWindow.isDestroyed()) {
      quickAskWindow.hide();
    }
  });
  quickAskWindow.on("closed", () => {
    quickAskWindow = null;
  });

  void quickAskWindow.loadFile(path.join(SHELL_DIR, "quick-ask.html"));
}

function openPairDialog(): void {
  if (pairWindow && !pairWindow.isDestroyed()) {
    pairWindow.show();
    pairWindow.focus();
    return;
  }
  pairWindow = new BrowserWindow({
    width: 500,
    height: 440,
    resizable: false,
    minimizable: false,
    maximizable: false,
    backgroundColor: getShellBgColor(),
    title: "Add or Pair Looper Server",
    webPreferences: {
      preload: PRELOAD_SHELL,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  pairWindow.on("closed", () => {
    pairWindow = null;
  });
  void pairWindow.loadFile(path.join(SHELL_DIR, "pair.html"));
}

async function handlePairingUri(uri: string): Promise<{ ok: boolean; error?: string }> {
  try {
    const parsed = parsePairingUri(uri);
    const chosen = await selectReachableEndpoint({
      primaryUrl: parsed.url,
      altUrl: parsed.altUrl,
      pinnedSha256: parsed.certSha256,
      timeoutMs: 800,
    });
    const pinForChosen = chosen.via === "direct" ? parsed.certSha256 : null;
    const deviceName = `${os.hostname()} (Looper Desktop)`;
    const exchanged = await exchangePairingCode({
      endpointUrl: chosen.url,
      code: parsed.code,
      deviceName,
      appVersion: app.getVersion(),
      pinnedSha256: pinForChosen,
    });
    const entry = serverStore!.addRemoteServer({
      name: parsed.name || exchanged.serverName,
      url: parsed.url,
      altUrl: parsed.altUrl,
      certSha256: parsed.certSha256,
      authMode: "device_token",
      deviceId: exchanged.deviceId,
      encryptedTokenB64: encryptSecret(exchanged.deviceToken),
    });
    activeServerTokens.set(entry.id, exchanged.deviceToken);
    activeServerResolvedUrls.set(entry.id, chosen.url);
    await attachActiveServer();
    showAndFocusMainWindow();
    return { ok: true };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

function showMessageDialog(options: Electron.MessageBoxOptions): Promise<Electron.MessageBoxReturnValue> {
  if (mainWindow && !mainWindow.isDestroyed()) {
    return dialog.showMessageBox(mainWindow, options);
  }
  return dialog.showMessageBox(options);
}

async function handleCheckForUpdates(): Promise<void> {
  if (isCheckingUpdates) return;
  isCheckingUpdates = true;
  try {
    const result = await checkForUpdates(app.getVersion());
    if (result.updateAvailable) {
      const notesPreview =
        result.notes.length > 600 ? `${result.notes.slice(0, 600).trimEnd()}…` : result.notes;
      const detailLines = [
        `当前版本：v${result.currentVersion}`,
        `最新版本：v${result.latestVersion}`,
      ];
      if (notesPreview) {
        detailLines.push("", notesPreview);
      }
      const choice = await showMessageDialog({
        type: "info",
        title: "发现新版本",
        message: `Looper v${result.latestVersion} 已发布`,
        detail: detailLines.join("\n"),
        buttons: ["前往发布页", "稍后再说"],
        defaultId: 0,
        cancelId: 1,
      });
      if (choice.response === 0 && isTrustedReleaseUrl(result.releaseUrl)) {
        void shell.openExternal(result.releaseUrl);
      }
    } else {
      await showMessageDialog({
        type: "info",
        title: "检查更新",
        message: "当前已是最新版本",
        detail: `当前版本：v${result.currentVersion}（最新发布：v${result.latestVersion}）`,
        buttons: ["好"],
        defaultId: 0,
      });
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    await showMessageDialog({
      type: "warning",
      title: "检查更新失败",
      message: "暂时无法获取最新版本信息",
      detail: message,
      buttons: ["好"],
      defaultId: 0,
    });
  } finally {
    isCheckingUpdates = false;
  }
}

function updateTrayMenu(): void {
  if (!tray || !serverStore) return;
  const active = getActiveServer();
  const servers = serverStore.list();

  const poolItems: Electron.MenuItemConstructorOptions[] =
    latestSummary.poolProviders.length > 0
      ? [
          { type: "separator" },
          { label: "Provider Account Pools", enabled: false },
          ...latestSummary.poolProviders.map((p) => {
            const pct = p.highestUtilizationPct !== null ? ` · max ${p.highestUtilizationPct}%` : "";
            const cool = p.exhaustedCount > 0 ? ` (${p.exhaustedCount} cooling)` : "";
            return {
              label: `  ${p.providerId}: ${p.activeCount}/${p.totalCount} active${pct}${cool}`,
              enabled: false,
            };
          }),
        ]
      : [];

  const statusLine = latestSummary.reachable
    ? `Running: ${latestSummary.runningTasks} · Attention: ${latestSummary.attentionTasks} · Ready: ${latestSummary.readyTasks}`
    : `Offline (${latestSummary.error || "unreachable"})`;

  const menu = Menu.buildFromTemplate([
    { label: `${active.name}${latestSummary.version ? ` (v${latestSummary.version})` : ""}`, enabled: false },
    { label: statusLine, enabled: false },
    ...poolItems,
    { type: "separator" },
    { label: "Open Workbench", accelerator: "CommandOrControl+Shift+L", click: () => showAndFocusMainWindow() },
    { label: "Quick Ask Manager…", accelerator: "Alt+Space", click: () => openQuickAskWindow() },
    { type: "separator" },
    {
      label: "Switch Server",
      submenu: [
        ...servers.map((s) => ({
          label: `${s.name} (${s.url})`,
          type: "radio" as const,
          checked: s.id === active.id,
          click: () => {
            serverStore!.setActive(s.id);
            void attachActiveServer();
          },
        })),
        { type: "separator" },
        { label: "+ Add / Pair Remote Server…", click: () => openPairDialog() },
      ],
    },
    {
      label: "Local Service",
      submenu: [
        {
          label: "Start Local Looper Service",
          click: () => {
            void runLooperServiceAction("start").then(() => attachActiveServer());
          },
        },
        {
          label: "Restart Local Looper Service",
          click: () => {
            void runLooperServiceAction("restart").then(() => attachActiveServer());
          },
        },
        {
          label: "Open serve.log",
          click: () => {
            void shell.openPath(resolveServeLogPath(resolveRuntimeRoot()));
          },
        },
        { type: "separator" },
        {
          label: `桌面控制服务 (Computer Use): ${latestDesktopServiceRunning ? "运行中" : "未启动"}`,
          submenu: [
            {
              label: latestDesktopServiceRunning ? "停止桌面控制服务" : "启动桌面控制服务",
              click: () => {
                const action = latestDesktopServiceRunning
                  ? desktopServiceManager.stop()
                  : desktopServiceManager.start();
                void action.then((res) => {
                  latestDesktopServiceRunning = res.running;
                  updateTrayMenu();
                });
              },
            },
            {
              label: "刷新桌面服务状态",
              click: () => {
                void desktopServiceManager.status().then((st) => {
                  latestDesktopServiceRunning = st.running;
                  updateTrayMenu();
                });
              },
            },
          ],
        },
      ],
    },
    { type: "separator" },
    {
      label: "检查更新…",
      click: () => {
        void handleCheckForUpdates();
      },
    },
    { type: "separator" },
    {
      label: "Quit Looper",
      accelerator: "CommandOrControl+Q",
      click: () => {
        isQuitting = true;
        app.quit();
      },
    },
  ]);

  tray.setToolTip(`Looper (${active.name}) — ${statusLine}`);
  tray.setContextMenu(menu);
}

function createMainWindow(): void {
  mainWindow = new BaseWindow({
    width: 1440,
    height: 920,
    minWidth: 960,
    minHeight: 640,
    show: !IS_SMOKE_TEST,
    backgroundColor: getShellBgColor(),
    title: "Looper",
    titleBarStyle: process.platform === "darwin" ? "hidden" : "default",
    trafficLightPosition: process.platform === "darwin" ? { x: 14, y: 11 } : undefined,
  });

  chromeView = new WebContentsView({
    webPreferences: {
      preload: PRELOAD_SHELL,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  mainWindow.contentView.addChildView(chromeView);
  void chromeView.webContents.loadFile(path.join(SHELL_DIR, "shell.html"));

  mainWindow.on("resize", layoutViews);
  mainWindow.on("close", (event) => {
    if (!isQuitting && !IS_HEADLESS_MODE && process.platform === "darwin") {
      event.preventDefault();
      mainWindow?.hide();
    }
  });
  mainWindow.on("closed", () => {
    mainWindow = null;
    chromeView = null;
    workspaceView = null;
    activeWorkspacePartitionId = null;
  });

  layoutViews();
}

function registerIpcHandlers(): void {
  ipcMain.handle("looper-shell:get-state", () => buildShellState());

  ipcMain.handle("looper-shell:open-server-menu", (_event, x: number, y: number) => {
    if (!mainWindow || !serverStore) return;
    const active = getActiveServer();
    const servers = serverStore.list();
    const items: Electron.MenuItemConstructorOptions[] = servers.map((s) => ({
      label: `${s.name} — ${s.url}`,
      type: "radio",
      checked: s.id === active.id,
      click: () => {
        serverStore!.setActive(s.id);
        void attachActiveServer();
      },
    }));
    const removable = servers.filter((s) => s.id !== LOCAL_SERVER_ID);
    if (removable.length > 0) {
      items.push(
        { type: "separator" },
        {
          label: "Remove Remote Server",
          submenu: removable.map((s) => ({
            label: s.name,
            click: () => {
              serverStore!.removeRemoteServer(s.id);
              activeServerTokens.delete(s.id);
              activeServerResolvedUrls.delete(s.id);
              void attachActiveServer();
            },
          })),
        },
      );
    }
    items.push(
      { type: "separator" },
      { label: "+ Add / Pair Remote Server…", click: () => openPairDialog() },
    );
    Menu.buildFromTemplate(items).popup({ window: mainWindow, x, y });
  });

  ipcMain.handle("looper-shell:open-service-menu", (_event, x: number, y: number) => {
    if (!mainWindow) return;
    const menu = Menu.buildFromTemplate([
      { label: "Start Local Looper Service", click: () => void runLooperServiceAction("start").then(() => attachActiveServer()) },
      { label: "Restart Local Looper Service", click: () => void runLooperServiceAction("restart").then(() => attachActiveServer()) },
      { label: "Open serve.log", click: () => void shell.openPath(resolveServeLogPath(resolveRuntimeRoot())) },
      { type: "separator" },
      { label: "Refresh Status Now", click: () => void pollSummaryNow() },
      { label: "Re-authenticate Local Session", click: () => void attachActiveServer() },
    ]);
    menu.popup({ window: mainWindow, x, y });
  });

  ipcMain.handle("looper-shell:open-pair-dialog", () => openPairDialog());
  ipcMain.handle("looper-shell:close-pair-dialog", () => {
    if (pairWindow && !pairWindow.isDestroyed()) pairWindow.close();
  });
  ipcMain.handle("looper-shell:open-quick-ask", () => openQuickAskWindow());
  ipcMain.handle("looper-shell:close-quick-ask", () => {
    if (quickAskWindow && !quickAskWindow.isDestroyed()) quickAskWindow.hide();
  });
  ipcMain.handle("looper-shell:reload-workspace", () => {
    workspaceView?.webContents.reload();
  });
  ipcMain.handle("looper-shell:retry-local-attach", async () => {
    await attachActiveServer();
  });
  ipcMain.handle("looper-shell:service-action", async (_event, action: LocalServiceAction) => {
    return runLooperServiceAction(action);
  });
  ipcMain.handle("looper-shell:open-serve-log", async () => {
    await shell.openPath(resolveServeLogPath(resolveRuntimeRoot()));
  });
  ipcMain.handle("looper-shell:pair-uri", async (_event, uri: string) => handlePairingUri(uri));
  ipcMain.handle(
    "looper-shell:add-manual-server",
    async (_event, input: { name: string; url: string; certSha256?: string }) => {
      try {
        serverStore!.addRemoteServer({
          name: input.name,
          url: input.url,
          certSha256: input.certSha256 || null,
          authMode: "cookie",
        });
        await attachActiveServer();
        return { ok: true };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle(
    "looper-shell:quick-ask-send",
    async (_event, text: string, openMainAfter: boolean) => {
      try {
        const server = getActiveServer();
        const targetUrl = getEffectiveUrl(server);
        const bearer = getBearerForServer(server);
        const cookieHeader = bearer ? null : await getCookieHeaderForServer(server, targetUrl);
        await sendQuickAskMessage({
          baseUrl: targetUrl,
          text,
          bearerToken: bearer,
          cookieHeader,
          pinnedSha256: server.certSha256,
        });
        if (openMainAfter) {
          showAndFocusMainWindow();
        }
        return { ok: true };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  // Workspace bridge (window.looperDesktop) — strictly local-only for opening paths!
  ipcMain.handle("looper-desktop:get-context", () => {
    const active = getActiveServer();
    return {
      isDesktop: true as const,
      isLocalServer: active.kind === "local",
      serverId: active.id,
      serverName: active.name,
    };
  });

  ipcMain.handle("looper-desktop:list-apps", () => {
    const active = getActiveServer();
    if (active.kind !== "local") return [];
    return detectInstalledApps().map(({ id, label }) => ({ id, label }));
  });

  ipcMain.handle(
    "looper-desktop:open-path",
    async (_event, dirPath: string, appId: WorktreeAppId = "finder") => {
      const active = getActiveServer();
      if (active.kind !== "local") {
        return { ok: false, error: "Opening local directories is only available on the Local Looper server" };
      }
      try {
        await openWorktreeInApp(dirPath, appId);
        return { ok: true };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle("looper-desktop:set-theme", (_event, pref: ThemePreference) => {
    if (pref === "dark" || pref === "light" || pref === "system") {
      applyNativeTheme(pref, path.join(app.getPath("userData"), "appearance.json"));
    }
  });

  const terminalManager = new DesktopTerminalManager({
    onData: (sessionId, data) => {
      if (workspaceView && !workspaceView.webContents.isDestroyed()) {
        workspaceView.webContents.send("looper-desktop:terminal-data", { sessionId, data });
      }
    },
    onExit: (sessionId, code) => {
      if (workspaceView && !workspaceView.webContents.isDestroyed()) {
        workspaceView.webContents.send("looper-desktop:terminal-exit", { sessionId, code });
      }
    },
  });

  app.on("before-quit", () => {
    terminalManager.closeAll();
  });

  ipcMain.handle("looper-desktop:terminal-open", (_event, cwd: string) => {
    const active = getActiveServer();
    if (active.kind !== "local") {
      return { ok: false, error: "Built-in terminal is only available on the Local Looper server" };
    }
    try {
      const info = terminalManager.open(cwd);
      return { ok: true, sessionId: info.sessionId, cwd: info.cwd };
    } catch (err) {
      return { ok: false, error: err instanceof Error ? err.message : String(err) };
    }
  });

  ipcMain.handle("looper-desktop:terminal-write", (_event, sessionId: string, data: string) => {
    return terminalManager.write(sessionId, data);
  });

  ipcMain.handle("looper-desktop:terminal-close", (_event, sessionId: string) => {
    return terminalManager.close(sessionId);
  });

  // Mode C local desktop-service controls — strictly gated to Local Looper server views!
  ipcMain.handle("looper-desktop:desktop-service-status", async () => {
    const active = getActiveServer();
    if (active.kind !== "local") {
      return { running: false, error: "Desktop service is only available on the Local Looper server" };
    }
    const status = await desktopServiceManager.status();
    latestDesktopServiceRunning = status.running;
    updateTrayMenu();
    return status;
  });

  ipcMain.handle("looper-desktop:desktop-service-start", async () => {
    const active = getActiveServer();
    if (active.kind !== "local") {
      return { ok: false, running: false, error: "Desktop service is only available on the Local Looper server" };
    }
    const res = await desktopServiceManager.start();
    latestDesktopServiceRunning = res.running;
    updateTrayMenu();
    return res;
  });

  ipcMain.handle("looper-desktop:desktop-service-stop", async () => {
    const active = getActiveServer();
    if (active.kind !== "local") {
      return { ok: false, running: false, error: "Desktop service is only available on the Local Looper server" };
    }
    const res = await desktopServiceManager.stop();
    latestDesktopServiceRunning = res.running;
    updateTrayMenu();
    return res;
  });
}

function extractPairingUriFromArgv(argv: string[]): string | null {
  for (const arg of argv) {
    if (arg.startsWith("looper://")) return arg;
  }
  return null;
}

if (!IS_HEADLESS_MODE) {
  const gotLock = app.requestSingleInstanceLock();
  if (!gotLock) {
    app.quit();
  } else {
    app.on("second-instance", (_event, commandLine) => {
      showAndFocusMainWindow();
      const uri = extractPairingUriFromArgv(commandLine);
      if (uri) {
        void handlePairingUri(uri);
      }
    });
  }
}

app.on("open-url", (event, url) => {
  event.preventDefault();
  if (app.isReady() && serverStore) {
    void handlePairingUri(url);
  } else {
    pendingDeepLinkUri = url;
  }
});

app.on("before-quit", () => {
  isQuitting = true;
  clearOfflineRetry();
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  globalShortcut.unregisterAll();
});

app.on("activate", () => {
  showAndFocusMainWindow();
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin" || IS_HEADLESS_MODE) {
    app.quit();
  }
});

async function runScreenshotCaptureAndExit(outDir: string): Promise<void> {
  const timer = setTimeout(() => {
    console.error(JSON.stringify({ ok: false, error: "Screenshot capture timed out after 25s" }));
    app.exit(1);
  }, 25_000);

  try {
    fs.mkdirSync(outDir, { recursive: true });
    await attachActiveServer();
    if (!workspaceView) {
      throw new Error("Workspace view not initialized");
    }
    const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
    await wait(1500);

    const captured: string[] = [];
    for (const mode of ["dark", "light"] as const) {
      applyNativeTheme(mode);
      await workspaceView.webContents.executeJavaScript(
        `localStorage.setItem("looper.theme", ${JSON.stringify(mode)});` +
          `document.documentElement.dataset.theme = ${JSON.stringify(mode)};` +
          `document.documentElement.style.colorScheme = ${JSON.stringify(mode)};` +
          `window.dispatchEvent(new CustomEvent("looper:theme-change", { detail: { preference: ${JSON.stringify(mode)}, resolved: ${JSON.stringify(mode)} } }));`,
      );
      await wait(700);
      const img = await workspaceView.webContents.capturePage();
      const target = path.join(outDir, `looper-desktop-${mode}.png`);
      fs.writeFileSync(target, img.toPNG());
      captured.push(target);
    }

    clearTimeout(timer);
    console.log(JSON.stringify({ ok: true, captured }, null, 2));
    app.exit(0);
  } catch (err) {
    clearTimeout(timer);
    console.error(JSON.stringify({ ok: false, error: err instanceof Error ? err.message : String(err) }));
    app.exit(1);
  }
}

async function runSmokeTestAndExit(): Promise<void> {
  const timer = setTimeout(() => {
    console.error(JSON.stringify({ ok: false, error: "Smoke test timed out after 15s" }));
    app.exit(1);
  }, 15_000);

  try {
    const server = getActiveServer();
    const localUrl = getEffectiveUrl(server);
    const attached = await attachActiveServer();
    const summary = await pollSummaryNow();
    const installedApps = detectInstalledApps().map((a) => a.id);
    clearTimeout(timer);
    const report = {
      ok: summary.reachable && attached.authenticated,
      url: localUrl,
      loadedUrl: attached.loadedUrl,
      authenticated: attached.authenticated,
      version: summary.version,
      runningTasks: summary.runningTasks,
      attentionTasks: summary.attentionTasks,
      poolProviders: summary.poolProviders,
      installedApps,
    };
    console.log(JSON.stringify(report, null, 2));
    app.exit(report.ok ? 0 : 1);
  } catch (err) {
    clearTimeout(timer);
    console.error(
      JSON.stringify({ ok: false, error: err instanceof Error ? err.message : String(err) }),
    );
    app.exit(1);
  }
}

app.whenReady().then(async () => {
  if (process.defaultApp && process.argv.length >= 2) {
    app.setAsDefaultProtocolClient("looper", process.execPath, [path.resolve(process.argv[1])]);
  } else {
    app.setAsDefaultProtocolClient("looper");
  }

  const localUrl = discoverLocalServerUrl(resolveRuntimeRoot());
  const appearancePath = path.join(app.getPath("userData"), "appearance.json");
  if (!IS_HEADLESS_MODE) {
    themePreference = loadThemePreference(appearancePath);
    nativeTheme.themeSource = themePreference;
  }
  nativeTheme.on("updated", () => {
    if (themePreference === "system") {
      applyNativeTheme("system");
    }
  });

  const storePath = IS_HEADLESS_MODE
    ? path.join(os.tmpdir(), `looper-desktop-smoke-${process.pid}.json`)
    : path.join(app.getPath("userData"), "servers.json");
  serverStore = new ServerStore(storePath, localUrl);

  registerIpcHandlers();
  createMainWindow();

  if (SCREENSHOT_DIR) {
    await runScreenshotCaptureAndExit(SCREENSHOT_DIR);
    return;
  }

  if (IS_SMOKE_TEST) {
    await runSmokeTestAndExit();
    return;
  }

  tray = new Tray(createTrayTemplateIcon());
  updateTrayMenu();

  globalShortcut.register("CommandOrControl+Shift+L", toggleMainWindow);
  globalShortcut.register("Alt+Space", openQuickAskWindow);

  const initialUri = pendingDeepLinkUri || extractPairingUriFromArgv(process.argv);
  if (initialUri) {
    pendingDeepLinkUri = null;
    await handlePairingUri(initialUri);
  } else {
    await attachActiveServer();
  }

  pollTimer = setInterval(() => {
    void pollSummaryNow();
  }, POLL_INTERVAL_MS);
});
