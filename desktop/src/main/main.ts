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
  clipboard,
  dialog,
  globalShortcut,
  ipcMain,
  nativeImage,
  nativeTheme,
  powerMonitor,
  safeStorage,
  screen,
  session,
  shell,
} from "electron";
import {
  type ChatMessagePreview,
  LocalAutoAuthGuard,
  type QuickAskAttachmentPayload,
  type QuickAskTargetRef,
  type ServerAuthParams,
  type ServerLiveSummary,
  createDirectTask,
  decryptSecretSafe,
  decryptSecretSafeDetailed,
  directHttpRequest,
  discoverLocalServerUrl,
  encryptSecretSafe,
  exchangeLocalSessionCookie,
  fetchAttentionCountIfEnabled,
  fetchOperatorChatTargets,
  fetchServerSummary,
  fetchTargetRecentMessages,
  fetchWaitingUserGates,
  isLoginRedirectUrl,
  readOperatorToken,
  replyToGate,
  resolveRuntimeRoot,
  sendQuickAskMessage,
  shouldAutoAuthLocalServer,
} from "../core/local-auth";
import { registerDesktopDoctorIpc } from "./ipc-desktop-doctor";
import { resolveSystemSettingsUrl } from "../core/desktop-service-manager";
import {
  createIntelligenceHealthCache,
  fetchIntelligenceHealthSummary,
} from "../core/intelligence-health";
import {
  type LocalServiceAction,
  resolveServeLogPath,
  runLooperServiceAction,
} from "../core/local-service";
import {
  type DesktopNotificationEventKind,
  NotificationCoalescer,
  extractHashFromUrl,
  getPresenceSnapshot,
  shouldSuppressForFocusedWindows,
} from "../core/notification-policy";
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
  type TrayGateItem,
  type TrayMenuAction,
  type TrayMenuNode,
  type TrayRunningTaskItem,
  buildTrayPresentation,
  computeNeedsYouCount,
} from "../core/tray-controller";
import {
  DEFAULT_WINDOW_HEIGHT,
  DEFAULT_WINDOW_WIDTH,
  MIN_WINDOW_HEIGHT,
  MIN_WINDOW_WIDTH,
  loadWindowState,
  saveWindowState,
} from "../core/window-state";
import {
  MIN_POPOUT_HEIGHT,
  MIN_POPOUT_WIDTH,
  PopoutBoundsStore,
  PopoutRegistry,
  buildPopoutUrl,
  buildSpecialistPopoutHash,
  derivePopoutKeyFromHash,
  isSameOriginPopoutUrl,
  normalizePopoutKey,
} from "../core/popout-window-manager";
import {
  type PersistedOpenPopoutWindow,
  type PopoutBounds,
  PopoutOpenWindowsStore,
} from "../core/popout-bounds";
import {
  BackgroundThrottlingLeaseManager,
  StartupDeferralQueue,
} from "../core/startup-deferral";
import {
  buildCreateManagerSessionBody,
  fetchLiveWorkers,
  fetchResidentSpecialists,
  parseManagerSessionRows,
  sendLiveWorkerMessage,
  setLiveWorkersReview,
} from "../core/live-workers";
import {
  type WorktreeAppId,
  detectInstalledApps,
  isWorktreeAppId,
  openWorktreeInApp,
  pickPreferredIdeApp,
  pickPreferredTerminalApp,
} from "../core/worktree-opener";
import { DesktopTerminalManager } from "../core/terminal-manager";
import { DesktopServiceManager } from "../core/desktop-service-manager";
import { EmbeddedBrowserManager } from "../core/embedded-browser-manager";
import { registerEmbeddedBrowserIpc } from "./ipc-embedded-browser";
import { checkForUpdates, isTrustedReleaseUrl } from "../core/update-checker";
import {
  type DesktopLocale,
  type ThemePreference,
  loadAppearanceConfig,
  localizeServerDisplayName,
  resolveDefaultDesktopLocale,
  saveAppearanceConfig,
} from "../core/appearance-store";
import { ShortcutStore } from "../core/shortcut-store";
import {
  GlobalShortcutManager,
  type ShortcutSetInput,
  type ShortcutStateSnapshot,
  type WorkbenchPaneId,
  getWorkbenchMenuShortcuts,
} from "../core/shortcut-manager";
import {
  type ContextSnapPayload,
  type ContextSnapSelection,
  type FrontmostAppSnapshot,
  captureContextSnap,
  formatContextSnapBlock,
  readMacFrontmostApp,
} from "../core/context-snap";
import {
  CoalescedRefreshScheduler,
  type DesktopRealtimeEvent,
  MainSseClient,
  isBotMailOperatorEscalation,
  isBotRoomOperatorEscalation,
  isFleetPulseTopic,
  parseBotMailUpdatedEvent,
  parseBotRoomMessageEvent,
  parseContractGateBlockedEvent,
  parseWorkItemNeedsYouEvent,
  parseWorkItemUpdatedEvent,
  shouldForwardEventToRenderers,
  shouldRefreshTrayForEvent,
  streamOperatorReplyEvents,
} from "./sse-client";
import {
  type BotCollabSummaryResult,
  fetchBotCollabSummary,
  registerBotCollabIpc,
} from "./ipc-bot-collab";
import {
  type WorkbenchFocusPaneInput,
  type WorkbenchJumpToDiffInput,
  type WorkbenchOpenDashboardInput,
  type WorkbenchOpenTaskDetailInput,
  buildDashboardRouteHash,
  buildTaskDetailRouteHash,
  parseLooperDeepLink,
  registerWorkbenchIpc,
  stopRemotePortForward,
} from "./ipc-workbench";
import {
  type WorkItem,
  type WorkItemAnswerInput,
  type WorkItemStatus,
  type WorkItemVia,
  type WorkItemWakeSourceKind,
  WorkItemConflictError,
  answerWorkItem,
  cancelWorkItem,
  doneWorkItem,
  getWorkItem,
  listWorkItems,
  setWorkItemStatus,
} from "../core/work-items";
import {
  type AutomationKind,
  getAutomation,
  listAutomations,
  registerWatchPrAutomation,
} from "../core/automations";
import { fetchContractGatesSummary } from "../core/contract-gates";
import {
  type FleetPulseSnapshot,
  FleetPulseStore,
  buildFleetSessionTree,
  buildSessionRouteHash,
  buildWorkerRouteHash,
  createWorkspaceSessionRoute,
  fetchFleetPulseSnapshot,
  flattenWorkerTree,
  formatBotDisplayName,
  formatFleetElapsed,
  formatWorkerSeatLabel,
} from "../core/fleet-pulse";
import {
  createQuickAskManagerSession,
  fetchBotSessionsForQuickAsk,
  fetchSessionRoutingEvents,
  reassignSessionBot,
  rerouteSessionEvent,
} from "../core/session-routing";
import { StandaloneEngineManager } from "../core/standalone-engine";
import {
  isRunningFromReadOnlyVolume,
  locateBundledRuntimeDir,
  resolveStandalonePaths,
} from "../core/standalone-paths";
import type { AppQuitPolicy, EngineMode } from "../core/standalone-state";

const CHROME_HEIGHT = 36;
const POLL_INTERVAL_MS = 15_000;
const SSE_TRAY_REFRESH_DEBOUNCE_MS = 250;
const SSE_TRAY_REFRESH_MAX_WAIT_MS = 1_500;
const OFFLINE_RETRY_MS = 3_000;
const WINDOW_STATE_SAVE_DEBOUNCE_MS = 250;
const QUICK_ASK_WIDTH = 680;
const QUICK_ASK_INITIAL_HEIGHT = 260;
const QUICK_ASK_MIN_HEIGHT = 180;
const QUICK_ASK_MAX_HEIGHT = 480;
const SHORTCUTS_POPOVER_WIDTH = 360;
const SHORTCUTS_POPOVER_HEIGHT = 432;
const FLEET_POPOVER_WIDTH = 468;
const FLEET_POPOVER_HEIGHT = 504;
const IS_SMOKE_TEST = process.argv.includes("--smoke-test");
const IS_STANDALONE_SMOKE_TEST = process.argv.includes("--standalone-smoke-test");
const SCREENSHOT_DIR_INDEX = process.argv.indexOf("--capture-screenshots");
const SCREENSHOT_DIR =
  SCREENSHOT_DIR_INDEX >= 0 && process.argv[SCREENSHOT_DIR_INDEX + 1]
    ? path.resolve(process.argv[SCREENSHOT_DIR_INDEX + 1])
    : null;
const IS_HEADLESS_MODE = IS_SMOKE_TEST || IS_STANDALONE_SMOKE_TEST || Boolean(SCREENSHOT_DIR);

type ResolvedTheme = "dark" | "light";

const SHELL_BG_DARK = "#151518";
const SHELL_BG_LIGHT = "#f1f0ec";
let themePreference: ThemePreference = "light";
let currentLocale: DesktopLocale = "en";
let persistedLocale: DesktopLocale | undefined;
let preferredIdeApp: WorktreeAppId | undefined;

function tx(zh: string, en: string): string {
  return currentLocale === "zh" ? zh : en;
}

function getAppearanceFilePath(): string {
  return path.join(app.getPath("userData"), "appearance.json");
}

function getShortcutsFilePath(): string {
  return IS_HEADLESS_MODE
    ? path.join(os.tmpdir(), `looper-desktop-shortcuts-${process.pid}.json`)
    : path.join(app.getPath("userData"), "shortcuts.json");
}

const SHELL_DIR = path.resolve(__dirname, "..", "shell");
const PRELOAD_SHELL = path.resolve(__dirname, "..", "preload", "preload-shell.js");
const PRELOAD_WORKSPACE = path.resolve(__dirname, "..", "preload", "preload-workspace.js");

let mainWindow: BaseWindow | null = null;
let chromeView: WebContentsView | null = null;
let workspaceView: WebContentsView | null = null;
let offlineStatusView: WebContentsView | null = null;
let standaloneEngine: StandaloneEngineManager | null = null;
let standaloneAvoidDefaultPort = false;
let quitConfirmedByUser = false;
let quickAskWindow: BrowserWindow | null = null;
let pendingQuickAskFrontmostApp: FrontmostAppSnapshot | null = null;
let quickAskOpenSeq = 0;
let pairWindow: BrowserWindow | null = null;
let shortcutsWindow: BrowserWindow | null = null;
let lastShortcutsWindowClosedAt = 0;
let fleetPopoverWindow: BrowserWindow | null = null;
let lastFleetPopoverClosedAt = 0;
let sharedTerminalManager: DesktopTerminalManager | null = null;
let embeddedBrowserManager: EmbeddedBrowserManager | null = null;
let tray: Tray | null = null;
let serverStore: ServerStore | null = null;
let shortcutManager: GlobalShortcutManager | null = null;
let isQuitting = false;
let isCheckingUpdates = false;
let pollTimer: NodeJS.Timeout | null = null;
let activeServerGeneration = 0;
let mainSseClient: MainSseClient | null = null;
const localAutoAuthGuard = new LocalAutoAuthGuard({
  maxAttempts: 2,
  windowMs: 30_000,
  cooldownMs: 1_500,
});
const inFlightWindowReloads = new Set<number>();
const traySummaryRefreshScheduler = new CoalescedRefreshScheduler({
  debounceMs: SSE_TRAY_REFRESH_DEBOUNCE_MS,
  maxWaitMs: SSE_TRAY_REFRESH_MAX_WAIT_MS,
  task: async () => {
    if (IS_HEADLESS_MODE || isQuitting) return;
    await pollSummaryNow(activeServerGeneration);
  },
});
const fleetPulseResyncScheduler = new CoalescedRefreshScheduler({
  debounceMs: SSE_TRAY_REFRESH_DEBOUNCE_MS,
  maxWaitMs: SSE_TRAY_REFRESH_MAX_WAIT_MS,
  task: async () => {
    if (IS_HEADLESS_MODE || isQuitting) return;
    const gen = activeServerGeneration;
    try {
      const auth = await getActiveServerAuthParams();
      if (gen !== activeServerGeneration) return;
      const snap = await fetchFleetPulseSnapshot({ ...auth, limit: 30 });
      if (gen !== activeServerGeneration) return;
      if (snap) {
        fleetPulseStore.applySnapshot(snap);
      }
    } catch {
      // Ignore transient fleet pulse resync failures
    }
  },
});
const fleetPulseStore = new FleetPulseStore({
  coalesceMs: 250,
  onEmit: (snapshot) => {
    broadcastFleetPulse(snapshot);
    updateTrayMenu();
  },
});
let activeQuickAskReplyStream: { runId: string; abort: () => void } | null = null;
let quickAskReplyStreamSeq = 0;
let offlineRetryTimer: NodeJS.Timeout | null = null;
let windowStateSaveTimer: NodeJS.Timeout | null = null;
let lastNormalMainBounds: { x: number; y: number; width: number; height: number } | null = null;
let lastNeedsYouCount = 0;
let lastWaitingGateKeys = new Set<string>();
let currentTrayIconVariant: "normal" | "attention" | null = null;
let pendingDeepLinkUri: string | null = null;
let activeWorkspacePartitionId: string | null = null;

const popOutWindows = new Set<BrowserWindow>();
const popOutWindowById = new Map<number, BrowserWindow>();
const popoutRegistry = new PopoutRegistry();
const popoutBoundsSaveTimers = new Map<number, NodeJS.Timeout>();
let popoutBoundsStore: PopoutBoundsStore | null = null;
let popoutOpenWindowsStore: PopoutOpenWindowsStore | null = null;
let hasRestoredPopoutsOnLaunch = false;
let systemLockedOrSuspended = false;
const throttlingManager = new BackgroundThrottlingLeaseManager();
let startupDeferralQueue: StartupDeferralQueue | null = null;
let mainWindowReadyFallbackTimer: NodeJS.Timeout | null = null;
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
let latestWaitingUserGates: TrayGateItem[] = [];
let latestWaitingUserGatesTotal = 0;
let latestNeedsYouWorkItems: WorkItem[] = [];
let latestNeedsYouWorkItemsTotal = 0;
let latestBotCollabSummary: BotCollabSummaryResult | null = null;
const latestBlockedContractGates = new Map<
  string,
  {
    packageId: string;
    repo: string;
    gateDecision: string;
    gateReasons: string[];
    workItemId: string | null;
    receivedAt: number;
  }
>();
let latestRunningTasks: TrayRunningTaskItem[] = [];
const latestConsensusConcernsByTask = new Map<string, number>();
let lastRunningTasksMap = new Map<string, TrayRunningTaskItem>();
let lastRunningTasksCount = 0;
let hasCompletedInitialPoll = false;
let latestAttentionTotal: number | null = null;
const notificationCoalescer = new NotificationCoalescer({ windowMs: 15_000 });
const desktopServiceManager = new DesktopServiceManager();
let latestDesktopServiceRunning = false;

interface QuickAskIpcTargetItem {
  kind: "manager" | "planner" | "session" | "new-session" | "specialist";
  id: string;
  taskId?: string;
  sessionId?: string;
  sessionKey?: string;
  sessionKind?: "operator" | "task" | "workspace" | "main";
  managerId?: string;
  specialistId?: string;
  projectId?: string | null;
  projectName?: string | null;
  runtimeState?: "working" | "needs_you" | "idle";
  primaryWorkDir?: string | null;
  worktreePath?: string | null;
  scope?: "global" | "project";
  roleKind?: "work" | "review";
  charter?: string;
  memoryVersion?: number | null;
  activeDispatchCount?: number;
  activeDirectChatDispatchId?: string | null;
  activeDirectChatSessionId?: string | null;
  channel?: string;
  name: string;
  status?: string;
  coordinatorMode?: string | null;
  activeWorkerCount?: number;
  totalWorkerCount?: number;
  requirement?: string;
  canSend: boolean;
}

interface QuickAskIpcTargetRef {
  kind: "manager" | "planner" | "task" | "session" | "new-session" | "specialist" | "live_worker";
  id?: string;
  taskId?: string;
  sessionId?: string;
  specialistId?: string;
  projectId?: string | null;
  dispatchId?: string;
}

function buildJsonAuthHeaders(
  bearerToken?: string | null,
  cookieHeader?: string | null,
): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (bearerToken && bearerToken.trim()) {
    headers.Authorization = `Bearer ${bearerToken.trim()}`;
  } else if (cookieHeader && cookieHeader.trim()) {
    headers.Cookie = cookieHeader.trim();
  }
  return headers;
}

async function fetchRunningTasksForTray(
  auth: ServerAuthParams,
  limit = 8,
): Promise<TrayRunningTaskItem[]> {
  try {
    const origin = new URL(auth.baseUrl).origin;
    const res = await directHttpRequest({
      url: `${origin}/api/v1/tasks/page`,
      method: "POST",
      headers: buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader),
      body: JSON.stringify({ group: "in_progress", limit }),
      timeoutMs: auth.timeoutMs ?? 4000,
      pinnedSha256: auth.pinnedSha256,
    });
    if (res.statusCode < 200 || res.statusCode >= 300) {
      return [];
    }
    const parsed = JSON.parse(res.body) as {
      status?: string;
      result?: {
        tasks?: Array<{
          task_id?: string;
          name?: string;
          requirement?: string;
          project_name?: string | null;
          status?: string;
        }>;
      };
    };
    if (parsed.status !== "ok" || !Array.isArray(parsed.result?.tasks)) {
      return [];
    }
    const items: TrayRunningTaskItem[] = [];
    for (const row of parsed.result.tasks) {
      const taskId = typeof row?.task_id === "string" ? row.task_id.trim() : "";
      if (!taskId) continue;
      const rawName =
        (typeof row.name === "string" && row.name.trim()) ||
        (typeof row.requirement === "string" && row.requirement.trim()) ||
        taskId;
      items.push({
        taskId,
        name: rawName,
        projectName:
          typeof row.project_name === "string" && row.project_name.trim()
            ? row.project_name.trim()
            : null,
        status: typeof row.status === "string" && row.status.trim() ? row.status.trim() : "running",
      });
    }
    return items.slice(0, limit);
  } catch {
    return [];
  }
}

async function stopTaskById(auth: ServerAuthParams, taskId: string): Promise<void> {
  const origin = new URL(auth.baseUrl).origin;
  const res = await directHttpRequest({
    url: `${origin}/api/v1/ops/task_control/stop`,
    method: "POST",
    headers: buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader),
    body: JSON.stringify({ task_id: taskId }),
    timeoutMs: auth.timeoutMs ?? 8000,
    pinnedSha256: auth.pinnedSha256,
  });
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(`Stop task failed with HTTP ${res.statusCode}: ${res.body.slice(0, 200)}`);
  }
  const parsed = JSON.parse(res.body) as {
    status?: string;
    error?: { message?: string };
  };
  if (parsed.status !== "ok") {
    throw new Error(parsed.error?.message || "Server rejected stop task request");
  }
}

function summarizeQuickAskSessionTitle(
  sessionId: string,
  namedTitle?: string | null,
  sessionTitle?: string | null,
  lastContent?: string | null,
  locale: DesktopLocale = currentLocale,
): string {
  if (namedTitle && namedTitle.trim()) return namedTitle.trim();
  if (sessionTitle && sessionTitle.trim()) return sessionTitle.trim();
  const compact = (lastContent || "").replace(/\s+/g, " ").trim();
  if (compact) {
    return compact.length > 28 ? `${compact.slice(0, 27).trimEnd()}…` : compact;
  }
  const suffix = sessionId.slice(-6) || sessionId;
  return locale === "zh" ? `会话 ${suffix}` : `Session ${suffix}`;
}

async function fetchQuickAskSessionTargets(
  auth: ServerAuthParams,
  limit = 10,
  managerIds: string[] = ["manager"],
): Promise<QuickAskIpcTargetItem[]> {
  const origin = new URL(auth.baseUrl).origin;
  const headers = buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader);
  const timeoutMs = auth.timeoutMs ?? 4000;

  const uniqueManagerIds: string[] = [];
  for (const rawId of managerIds) {
    const clean = typeof rawId === "string" ? rawId.trim() : "";
    if (!clean || uniqueManagerIds.includes(clean)) continue;
    uniqueManagerIds.push(clean);
    if (uniqueManagerIds.length >= 5) break;
  }
  if (uniqueManagerIds.length === 0) {
    uniqueManagerIds.push("manager");
  }

  const [botSessionsRes, perManagerResults] = await Promise.all([
    fetchBotSessionsForQuickAsk({ ...auth, limit: 30 }).catch(() => ({
      supported: false,
      items: [],
    })),
    Promise.all(
      uniqueManagerIds.map(async (managerId) => {
        const isDefault = managerId === "manager";
        const [chatRes, runtimeRes] = await Promise.allSettled([
          directHttpRequest({
            url: `${origin}/api/v1/operator_chat/sessions`,
            method: "POST",
            headers,
            body: isDefault ? "{}" : JSON.stringify({ manager: managerId }),
            timeoutMs,
            pinnedSha256: auth.pinnedSha256,
          }),
          directHttpRequest({
            url: `${origin}/api/v1/manager_sessions/list`,
            method: "POST",
            headers,
            body: isDefault ? "{}" : JSON.stringify({ manager_id: managerId }),
            timeoutMs,
            pinnedSha256: auth.pinnedSha256,
          }),
        ]);
        return { managerId, chatRes, runtimeRes };
      }),
    ),
  ]);

  const merged = new Map<
    string,
    {
      managerId: string;
      sessionId: string;
      sessionKey?: string;
      sessionKind: "operator" | "task" | "workspace" | "main";
      taskId?: string;
      status?: string;
      projectId?: string | null;
      projectName?: string | null;
      runtimeState?: "working" | "needs_you" | "idle";
      primaryWorkDir?: string | null;
      worktreePath?: string | null;
      coordinatorMode?: string | null;
      activeWorkerCount?: number;
      totalWorkerCount?: number;
      name: string;
      channel: string;
      lastActivityAt: number;
      state: "active" | "archived";
    }
  >();

  for (const s of botSessionsRes.items) {
    if (s.status === "archived" || s.sessionKey === "main") continue;
    const chatId = s.chatSessionId || s.sessionKey;
    const mapKey = `${s.botId}::${chatId}`;
    const skind: "operator" | "task" | "workspace" | "main" =
      s.kind === "task" || Boolean(s.legacyTaskId)
        ? "task"
        : s.kind === "workspace"
          ? "workspace"
          : s.kind === "main"
            ? "main"
            : "operator";
    merged.set(mapKey, {
      managerId: s.botId,
      sessionId: chatId,
      sessionKey: s.sessionKey,
      sessionKind: skind,
      taskId: s.legacyTaskId ?? undefined,
      status: s.taskStatus ?? s.runtimeState,
      projectId: s.projectId,
      projectName: s.projectName,
      runtimeState: s.runtimeState,
      primaryWorkDir: s.primaryWorkDir,
      worktreePath: s.worktreePath,
      activeWorkerCount: s.activeWorkerCount,
      totalWorkerCount: s.totalWorkerCount,
      name: s.title,
      channel: s.channel || "web",
      lastActivityAt: s.lastActiveAt ? Date.parse(s.lastActiveAt) || 0 : 0,
      state: "active",
    });
  }

  for (const { managerId, chatRes, runtimeRes } of perManagerResults) {
    const runtimeMeta = new Map<string, ReturnType<typeof parseManagerSessionRows>[number]>();
    if (
      runtimeRes.status === "fulfilled" &&
      runtimeRes.value.statusCode >= 200 &&
      runtimeRes.value.statusCode < 300
    ) {
      for (const row of parseManagerSessionRows(runtimeRes.value.body, managerId)) {
        runtimeMeta.set(row.sessionId, row);
      }
    }

    if (
      chatRes.status === "fulfilled" &&
      chatRes.value.statusCode >= 200 &&
      chatRes.value.statusCode < 300
    ) {
      try {
        const parsed = JSON.parse(chatRes.value.body) as {
          status?: string;
          result?: {
            sessions?: Array<{
              session_id?: string;
              channel?: string;
              title?: string | null;
              state?: string;
              last_content?: string | null;
              last_message_at?: string | null;
              first_message_at?: string | null;
            }>;
          };
        };
        const rows =
          parsed.status === "ok" && Array.isArray(parsed.result?.sessions)
            ? parsed.result.sessions
            : [];
        for (const row of rows) {
          const sid = typeof row?.session_id === "string" ? row.session_id.trim() : "";
          if (!sid) continue;
          const meta = runtimeMeta.get(sid);
          const ownerId = meta?.managerId || managerId;
          const mapKey = `${ownerId}::${sid}`;
          const existing = merged.get(mapKey);
          const state: "active" | "archived" =
            meta?.state ?? (row.state === "archived" ? "archived" : "active");
          const activityRaw =
            row.last_message_at || meta?.lastActiveAt || row.first_message_at || "";
          const activityMs = activityRaw ? Date.parse(activityRaw) || 0 : 0;
          merged.set(mapKey, {
            ...existing,
            managerId: ownerId,
            sessionId: sid,
            sessionKey: existing?.sessionKey ?? meta?.key,
            sessionKind: existing?.sessionKind ?? meta?.sessionKind ?? "operator",
            taskId: existing?.taskId ?? meta?.taskId,
            status: existing?.status ?? meta?.taskStatus ?? undefined,
            coordinatorMode: meta?.coordinatorMode ?? existing?.coordinatorMode,
            activeWorkerCount: existing?.activeWorkerCount ?? meta?.activeWorkerCount,
            totalWorkerCount: existing?.totalWorkerCount ?? meta?.totalWorkerCount,
            name:
              existing?.name ||
              summarizeQuickAskSessionTitle(
                meta?.taskId || sid,
                meta?.name,
                row.title,
                row.last_content,
              ),
            channel: typeof row.channel === "string" && row.channel ? row.channel : existing?.channel || "web",
            lastActivityAt: Math.max(existing?.lastActivityAt ?? 0, activityMs),
            state,
          });
        }
      } catch {
        // Ignore malformed operator_chat/sessions payload
      }
    }

    for (const [sid, meta] of runtimeMeta.entries()) {
      const mapKey = `${meta.managerId}::${sid}`;
      if (merged.has(mapKey)) continue;
      merged.set(mapKey, {
        managerId: meta.managerId,
        sessionId: sid,
        sessionKey: meta.key,
        sessionKind: meta.sessionKind,
        taskId: meta.taskId,
        status: meta.taskStatus ?? undefined,
        coordinatorMode: meta.coordinatorMode,
        activeWorkerCount: meta.activeWorkerCount,
        totalWorkerCount: meta.totalWorkerCount,
        name:
          meta.name ||
          (meta.sessionKind === "task" && meta.taskId
            ? meta.taskId
            : summarizeQuickAskSessionTitle(sid, meta.name, null, null)),
        channel: "web",
        lastActivityAt: meta.lastActiveAt ? Date.parse(meta.lastActiveAt) || 0 : 0,
        state: meta.state,
      });
    }
  }

  return [...merged.values()]
    .filter((item) => item.state !== "archived")
    .sort((a, b) => b.lastActivityAt - a.lastActivityAt)
    .slice(0, limit)
    .map<QuickAskIpcTargetItem>((item) => ({
      kind: "session",
      id: item.managerId,
      managerId: item.managerId,
      sessionId: item.sessionId,
      ...(item.sessionKey ? { sessionKey: item.sessionKey } : {}),
      sessionKind: item.sessionKind,
      ...(item.taskId ? { taskId: item.taskId } : {}),
      ...(item.status ? { status: item.status } : {}),
      ...(item.projectId !== undefined ? { projectId: item.projectId } : {}),
      ...(item.projectName !== undefined ? { projectName: item.projectName } : {}),
      ...(item.runtimeState ? { runtimeState: item.runtimeState } : {}),
      ...(item.primaryWorkDir !== undefined ? { primaryWorkDir: item.primaryWorkDir } : {}),
      ...(item.worktreePath !== undefined ? { worktreePath: item.worktreePath } : {}),
      ...(item.coordinatorMode !== undefined ? { coordinatorMode: item.coordinatorMode } : {}),
      ...(item.activeWorkerCount !== undefined ? { activeWorkerCount: item.activeWorkerCount } : {}),
      ...(item.totalWorkerCount !== undefined ? { totalWorkerCount: item.totalWorkerCount } : {}),
      channel: item.channel,
      name: item.name,
      canSend: true,
    }));
}

async function fetchMessagesForSessionId(
  auth: ServerAuthParams,
  sessionId: string,
  managerId?: string,
  limit = 3,
): Promise<ChatMessagePreview[]> {
  try {
    const origin = new URL(auth.baseUrl).origin;
    const res = await directHttpRequest({
      url: `${origin}/api/v1/operator_chat/messages`,
      method: "POST",
      headers: buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader),
      body: JSON.stringify({
        session_id: sessionId,
        limit,
        ...(managerId && managerId !== "manager" ? { manager: managerId } : {}),
      }),
      timeoutMs: auth.timeoutMs ?? 4000,
      pinnedSha256: auth.pinnedSha256,
    });
    if (res.statusCode < 200 || res.statusCode >= 300) {
      return [];
    }
    const parsed = JSON.parse(res.body) as {
      status?: string;
      result?: {
        messages?: Array<{
          message_id?: string;
          role?: string;
          content?: string;
          created_at?: string;
        }>;
      };
    };
    const rawList = Array.isArray(parsed.result?.messages) ? parsed.result.messages : [];
    return rawList
      .slice(-limit)
      .filter((m) => m && typeof m.content === "string")
      .map((m) => ({
        messageId: typeof m.message_id === "string" ? m.message_id : "",
        role: typeof m.role === "string" ? m.role : "assistant",
        content: m.content ?? "",
        createdAt: typeof m.created_at === "string" ? m.created_at : "",
      }));
  } catch {
    return [];
  }
}

function buildQuickAskSessionName(promptText: string, locale: DesktopLocale, withTimeSuffix = false): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  const stamp = `${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  const fallback = locale === "zh" ? `会话 ${stamp}` : `Session ${stamp}`;

  const firstLine = promptText
    .split(/\r?\n/, 1)[0]
    .replace(/[\p{C}\u2028\u2029]/gu, " ")
    .replace(/\s+/g, " ")
    .trim();

  if (!firstLine) {
    return fallback;
  }
  const lower = firstLine.toLowerCase();
  if (lower === "main" || firstLine === "主会话") {
    return fallback;
  }
  if (withTimeSuffix) {
    const shortStamp = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
    const maxBase = 40 - shortStamp.length - 1;
    const base = firstLine.length > maxBase ? firstLine.slice(0, maxBase).trimEnd() : firstLine;
    return `${base} ${shortStamp}`.slice(0, 40);
  }
  return firstLine.length > 36 ? firstLine.slice(0, 36).trimEnd() : firstLine;
}

async function createFreshOperatorSession(
  auth: ServerAuthParams,
  promptText: string,
  locale: DesktopLocale,
  managerId = "manager",
): Promise<string> {
  const origin = new URL(auth.baseUrl).origin;
  const headers = buildJsonAuthHeaders(auth.bearerToken, auth.cookieHeader);
  const timeoutMs = auth.timeoutMs ?? 6000;

  for (const withTimeSuffix of [false, true]) {
    try {
      const name = buildQuickAskSessionName(promptText, locale, withTimeSuffix);
      const res = await directHttpRequest({
        url: `${origin}/api/v1/manager_sessions/create`,
        method: "POST",
        headers,
        body: JSON.stringify(buildCreateManagerSessionBody(name, managerId)),
        timeoutMs,
        pinnedSha256: auth.pinnedSha256,
      });
      if (res.statusCode >= 200 && res.statusCode < 300) {
        const parsed = JSON.parse(res.body) as {
          status?: string;
          result?: { session_id?: string };
        };
        if (parsed.status === "ok" && typeof parsed.result?.session_id === "string" && parsed.result.session_id) {
          return parsed.result.session_id;
        }
      }
      // Retry with timestamp suffix only if the first attempt collided on name_taken
      if (!withTimeSuffix && res.body.includes("name_taken")) {
        continue;
      }
      break;
    } catch {
      break;
    }
  }
  return `session-qa-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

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
 * Generate a crisp 18x18 ring PNG in memory for the macOS Menu Bar Tray.
 * In "normal" mode, renders as a macOS template image; in "attention" mode, adds
 * a vivid amber badge dot in the upper-right corner.
 */
function createTrayIcon(variant: "normal" | "attention" = "normal"): Electron.NativeImage {
  const size = 18;
  const rows: Buffer[] = [];
  const cx = (size - 1) / 2;
  const cy = (size - 1) / 2;
  const dotCx = 13.6;
  const dotCy = 4.2;
  const isAttention = variant === "attention";
  const ringShade = isAttention && nativeTheme.shouldUseDarkColors ? 240 : 24;

  for (let y = 0; y < size; y += 1) {
    const row = Buffer.alloc(1 + size * 4, 0);
    for (let x = 0; x < size; x += 1) {
      const idx = 1 + x * 4;
      const dotDist = Math.hypot(x - dotCx, y - dotCy);
      if (isAttention && dotDist <= 3.1) {
        // Amber attention badge (#f59e0b)
        row[idx] = 245;
        row[idx + 1] = 158;
        row[idx + 2] = 11;
        row[idx + 3] = 255;
        continue;
      }
      if (isAttention && dotDist <= 4.1) {
        // Cutout halo around amber dot so the badge reads crisply
        continue;
      }
      const dist = Math.hypot(x - cx, y - cy);
      // Clean double-loop ring silhouette (outer ring + inner dot)
      const inRing = dist >= 4.2 && dist <= 7.2;
      const inCenter = dist <= 1.8;
      if (inRing || inCenter) {
        row[idx] = isAttention ? ringShade : 0;
        row[idx + 1] = isAttention ? ringShade : 0;
        row[idx + 2] = isAttention ? ringShade : 0;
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
    img.setTemplateImage(!isAttention);
  }
  return img;
}

function encryptSecret(plaintext: string): string {
  return encryptSecretSafe(plaintext, safeStorage);
}

function decryptSecret(encoded?: string | null): string | null {
  return decryptSecretSafe(encoded, safeStorage);
}

function getActiveServer(): LooperServerEntry {
  if (!serverStore) {
    throw new Error("ServerStore not initialized");
  }
  return serverStore.getActive();
}

function getActiveLocalRuntimeRoot(): string {
  return standaloneEngine ? standaloneEngine.getActiveLocalRuntimeRoot() : resolveRuntimeRoot();
}

function getEffectiveUrl(server: LooperServerEntry): string {
  if (server.kind === "local") {
    const discovered = discoverLocalServerUrl(getActiveLocalRuntimeRoot());
    if (server.url !== discovered && serverStore) {
      serverStore.setLocalUrl(discovered);
    }
    return discovered;
  }
  return activeServerResolvedUrls.get(server.id) || server.url;
}

function getBearerForServer(server: LooperServerEntry): string | null {
  const effectiveUrl = getEffectiveUrl(server);
  if (shouldAutoAuthLocalServer(server, effectiveUrl)) {
    return readOperatorToken(getActiveLocalRuntimeRoot());
  }
  if (server.authMode === "device_token") {
    const cached = activeServerTokens.get(server.id);
    if (cached) return cached;
    const decoded = decryptSecretSafeDetailed(server.encryptedTokenB64, safeStorage);
    if (decoded.status === "ok" && decoded.value) {
      activeServerTokens.set(server.id, decoded.value);
      return decoded.value;
    }
  }
  return null;
}

async function ensureLocalSessionCookieForPartition(
  server: LooperServerEntry,
  targetUrl: string,
  partSession: Electron.Session,
): Promise<{ authenticated: boolean; tokenPresent: boolean; error?: string }> {
  if (!shouldAutoAuthLocalServer(server, targetUrl)) {
    return { authenticated: false, tokenPresent: false };
  }
  const token = readOperatorToken(getActiveLocalRuntimeRoot());
  if (!token) {
    return { authenticated: false, tokenPresent: false, error: "local operator-token missing" };
  }
  try {
    const cookie = await exchangeLocalSessionCookie({
      baseUrl: targetUrl,
      token,
      pinnedSha256: server.certSha256,
    });
    await partSession.cookies.set({
      url: cookie.url,
      name: cookie.name,
      value: cookie.value,
      path: cookie.path,
      httpOnly: cookie.httpOnly,
      secure: cookie.secure,
      sameSite: cookie.sameSite,
      ...(cookie.expirationDate !== undefined ? { expirationDate: cookie.expirationDate } : {}),
    });
    return { authenticated: true, tokenPresent: true };
  } catch (err) {
    return {
      authenticated: false,
      tokenPresent: true,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

async function recoverLocalLoopbackSession(
  server: LooperServerEntry,
  targetUrl: string,
  webContents: Electron.WebContents,
  fallbackUrl?: string,
): Promise<boolean> {
  if (isQuitting || webContents.isDestroyed() || !shouldAutoAuthLocalServer(server, targetUrl)) {
    return false;
  }
  const gen = activeServerGeneration;
  const partSession = session.fromPartition(`persist:looper-${server.id}`);
  const outcome = await localAutoAuthGuard.runCoalesced(async () => {
    const res = await ensureLocalSessionCookieForPartition(server, targetUrl, partSession);
    return res.authenticated;
  });
  if (!outcome.ok || isQuitting || gen !== activeServerGeneration) {
    return false;
  }
  if (!webContents.isDestroyed() && !inFlightWindowReloads.has(webContents.id)) {
    const currentUrl = webContents.getURL();
    let shouldReload = !currentUrl || isLoginRedirectUrl(currentUrl, targetUrl);
    if (!shouldReload && currentUrl) {
      try {
        shouldReload = new URL(currentUrl).origin === new URL(targetUrl).origin;
      } catch {
        shouldReload = false;
      }
    }
    if (shouldReload) {
      const destination =
        !currentUrl || isLoginRedirectUrl(currentUrl, targetUrl)
          ? (fallbackUrl ?? defaultWorkLandingUrl(targetUrl))
          : currentUrl;
      const wcId = webContents.id;
      inFlightWindowReloads.add(wcId);
      try {
        await webContents.loadURL(destination);
      } catch {
        // Ignore navigation aborted by a concurrent user navigation.
      } finally {
        inFlightWindowReloads.delete(wcId);
      }
    }
  }
  if (!outcome.shared) {
    void pollSummaryNow(gen);
    ensureMainSseClientStarted(true);
  }
  return true;
}

function attachLoopbackLoginRecoveryListeners(
  webContents: Electron.WebContents,
  server: LooperServerEntry,
  targetUrl: string,
  fallbackUrl?: string,
): void {
  if (!shouldAutoAuthLocalServer(server, targetUrl)) {
    return;
  }
  const onMaybeLogin = (_ev: Electron.Event, navUrl: string) => {
    if (isLoginRedirectUrl(navUrl, targetUrl)) {
      void recoverLocalLoopbackSession(server, targetUrl, webContents, fallbackUrl);
    }
  };
  webContents.on("did-navigate", onMaybeLogin);
  webContents.on("did-redirect-navigation", onMaybeLogin);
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

  // On loopback servers only, silently recover from 401 API responses (e.g. expired session
  // or post-upgrade cookie store reset) using the bounded auto-auth guard.
  if (shouldAutoAuthLocalServer(server, targetUrl)) {
    partSession.webRequest.onCompleted({ urls: [`${origin}/api/*`] }, (details) => {
      if (details.statusCode !== 401) {
        return;
      }
      let targetWc: Electron.WebContents | null = null;
      if (
        workspaceView &&
        !workspaceView.webContents.isDestroyed() &&
        (details.webContentsId === undefined || workspaceView.webContents.id === details.webContentsId)
      ) {
        targetWc = workspaceView.webContents;
      } else if (details.webContentsId !== undefined) {
        for (const win of popOutWindows) {
          if (!win.isDestroyed() && !win.webContents.isDestroyed() && win.webContents.id === details.webContentsId) {
            targetWc = win.webContents;
            break;
          }
        }
      }
      if (targetWc) {
        void recoverLocalLoopbackSession(server, targetUrl, targetWc);
      }
    });
  } else {
    partSession.webRequest.onCompleted(null);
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

function saveAppearanceSafely(filePath: string): void {
  try {
    saveAppearanceConfig(filePath, {
      themePreference,
      ...(persistedLocale ? { locale: persistedLocale } : {}),
      ...(preferredIdeApp ? { preferredIdeApp } : {}),
    });
  } catch {
    // Non-fatal in ephemeral smoke runs.
  }
}

function applyNativeTheme(pref: ThemePreference, persistPath?: string): void {
  themePreference = pref;
  nativeTheme.themeSource = pref;
  if (persistPath && !IS_HEADLESS_MODE) {
    saveAppearanceSafely(persistPath);
  }
  const bg = getShellBgColor();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBackgroundColor(bg);
  }
  if (pairWindow && !pairWindow.isDestroyed()) {
    pairWindow.setBackgroundColor(bg);
  }
  if (shortcutsWindow && !shortcutsWindow.isDestroyed()) {
    shortcutsWindow.setBackgroundColor(bg);
  }
  if (fleetPopoverWindow && !fleetPopoverWindow.isDestroyed()) {
    fleetPopoverWindow.setBackgroundColor(bg);
  }
  for (const win of popOutWindows) {
    if (!win.isDestroyed()) {
      win.setBackgroundColor(bg);
    }
  }
  if (tray && currentTrayIconVariant === "attention") {
    tray.setImage(createTrayIcon("attention"));
  }
  broadcastShellState();
}

function syncLocaleToWebContents(wc: Electron.WebContents, next: DesktopLocale): void {
  if (wc.isDestroyed()) return;
  const htmlLang = next === "zh" ? "zh-CN" : "en";
  const script =
    `(() => {` +
    `try { window.localStorage.setItem("looper.locale", ${JSON.stringify(next)}); } catch {}` +
    `if (typeof document !== "undefined") { document.documentElement.lang = ${JSON.stringify(htmlLang)}; }` +
    `window.dispatchEvent(new CustomEvent("looper:locale-change", { detail: { locale: ${JSON.stringify(next)} } }));` +
    `})();`;
  void wc.executeJavaScript(script).catch(() => {});
}

function applyDesktopLocale(
  next: DesktopLocale,
  options?: { persistPath?: string; syncWorkspace?: boolean },
): void {
  currentLocale = next;
  if (options?.persistPath && !IS_HEADLESS_MODE) {
    persistedLocale = next;
    saveAppearanceSafely(options.persistPath);
  }
  if (pairWindow && !pairWindow.isDestroyed()) {
    pairWindow.setTitle(tx("添加或配对 Looper 服务器", "Add or Pair Looper Server"));
  }
  setupApplicationMenu();
  broadcastShellState();
  if (options?.syncWorkspace !== false) {
    if (workspaceView && !workspaceView.webContents.isDestroyed()) {
      syncLocaleToWebContents(workspaceView.webContents, next);
    }
    for (const win of popOutWindows) {
      if (!win.isDestroyed() && !win.webContents.isDestroyed()) {
        syncLocaleToWebContents(win.webContents, next);
      }
    }
  }
}

function buildLanguageSubmenu(): Electron.MenuItemConstructorOptions[] {
  return [
    {
      label: "中文 (简体)",
      type: "radio",
      checked: currentLocale === "zh",
      click: () =>
        applyDesktopLocale("zh", {
          persistPath: getAppearanceFilePath(),
          syncWorkspace: true,
        }),
    },
    {
      label: "English",
      type: "radio",
      checked: currentLocale === "en",
      click: () =>
        applyDesktopLocale("en", {
          persistPath: getAppearanceFilePath(),
          syncWorkspace: true,
        }),
    },
  ];
}

function getCurrentNeedsYouCount(): number {
  return computeNeedsYouCount({
    reachable: latestSummary.reachable,
    attentionTotal: latestAttentionTotal,
    waitingUserGatesTotal: latestWaitingUserGatesTotal,
    attentionTasksCount: latestSummary.attentionTasks,
    needsYouWorkItemsTotal: latestNeedsYouWorkItemsTotal,
    blockedContractGatesCount: latestBlockedContractGates.size,
    pendingBotHandoffsCount: latestBotCollabSummary?.pendingHandoffCount ?? 0,
    circuitBrokenBotMailCount: latestBotCollabSummary?.circuitBrokenCount ?? 0,
  });
}

function buildShellState() {
  const active = getActiveServer();
  const servers = serverStore!.list();
  return {
    resolvedTheme: getResolvedTheme(),
    themePreference,
    locale: currentLocale,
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
    needsYouCount: getCurrentNeedsYouCount(),
    waitingUserGates: latestWaitingUserGates,
    waitingUserGatesTotal: latestWaitingUserGatesTotal,
    needsYouWorkItems: latestNeedsYouWorkItems,
    needsYouWorkItemsTotal: latestNeedsYouWorkItemsTotal,
    blockedContractGatesCount: latestBlockedContractGates.size,
    botCollabSummary: latestBotCollabSummary,
    preferredIdeApp: preferredIdeApp ?? null,
    shortcuts: shortcutManager?.getState(),
    standaloneEngine: standaloneEngine?.getSnapshot() ?? null,
  };
}

function broadcastShortcutState(state: ShortcutStateSnapshot): void {
  if (chromeView && !chromeView.webContents.isDestroyed()) {
    chromeView.webContents.send("shortcuts:changed", state);
  }
  if (shortcutsWindow && !shortcutsWindow.isDestroyed() && !shortcutsWindow.webContents.isDestroyed()) {
    shortcutsWindow.webContents.send("shortcuts:changed", state);
  }
  if (quickAskWindow && !quickAskWindow.isDestroyed() && !quickAskWindow.webContents.isDestroyed()) {
    quickAskWindow.webContents.send("shortcuts:changed", state);
  }
  if (pairWindow && !pairWindow.isDestroyed() && !pairWindow.webContents.isDestroyed()) {
    pairWindow.webContents.send("shortcuts:changed", state);
  }
  setupApplicationMenu();
  broadcastShellState();
}

function isTrustedShellSender(sender: Electron.WebContents): boolean {
  if (chromeView && !chromeView.webContents.isDestroyed() && chromeView.webContents === sender) {
    return true;
  }
  if (
    shortcutsWindow &&
    !shortcutsWindow.isDestroyed() &&
    !shortcutsWindow.webContents.isDestroyed() &&
    shortcutsWindow.webContents === sender
  ) {
    return true;
  }
  if (
    fleetPopoverWindow &&
    !fleetPopoverWindow.isDestroyed() &&
    !fleetPopoverWindow.webContents.isDestroyed() &&
    fleetPopoverWindow.webContents === sender
  ) {
    return true;
  }
  if (
    quickAskWindow &&
    !quickAskWindow.isDestroyed() &&
    !quickAskWindow.webContents.isDestroyed() &&
    quickAskWindow.webContents === sender
  ) {
    return true;
  }
  if (
    pairWindow &&
    !pairWindow.isDestroyed() &&
    !pairWindow.webContents.isDestroyed() &&
    pairWindow.webContents === sender
  ) {
    return true;
  }
  if (
    offlineStatusView &&
    !offlineStatusView.webContents.isDestroyed() &&
    offlineStatusView.webContents === sender
  ) {
    return true;
  }
  return false;
}

function broadcastFleetPulse(snapshot: FleetPulseSnapshot): void {
  if (chromeView && !chromeView.webContents.isDestroyed()) {
    chromeView.webContents.send("shell:fleet-pulse", snapshot);
  }
  if (
    fleetPopoverWindow &&
    !fleetPopoverWindow.isDestroyed() &&
    !fleetPopoverWindow.webContents.isDestroyed()
  ) {
    fleetPopoverWindow.webContents.send("shell:fleet-pulse", snapshot);
  }
  if (quickAskWindow && !quickAskWindow.isDestroyed() && !quickAskWindow.webContents.isDestroyed()) {
    quickAskWindow.webContents.send("shell:fleet-pulse", snapshot);
  }
}

function scheduleFleetPulseResync(): void {
  if (IS_HEADLESS_MODE || isQuitting) return;
  fleetPulseResyncScheduler.trigger();
}

function broadcastShellState(): void {
  if (!serverStore) return;
  const payload = buildShellState();
  if (chromeView && !chromeView.webContents.isDestroyed()) {
    chromeView.webContents.send("looper-shell:state", payload);
  }
  if (offlineStatusView && !offlineStatusView.webContents.isDestroyed()) {
    offlineStatusView.webContents.send("looper-shell:state", payload);
  }
  if (quickAskWindow && !quickAskWindow.isDestroyed()) {
    quickAskWindow.webContents.send("looper-shell:state", payload);
  }
  if (pairWindow && !pairWindow.isDestroyed()) {
    pairWindow.webContents.send("looper-shell:state", payload);
  }
  if (shortcutsWindow && !shortcutsWindow.isDestroyed()) {
    shortcutsWindow.webContents.send("looper-shell:state", payload);
  }
  if (fleetPopoverWindow && !fleetPopoverWindow.isDestroyed()) {
    fleetPopoverWindow.webContents.send("looper-shell:state", payload);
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
  if (offlineStatusView) {
    offlineStatusView.setBounds({
      x: 0,
      y: CHROME_HEIGHT,
      width,
      height: Math.max(0, height - CHROME_HEIGHT),
    });
  }
}

function destroyOfflineStatusView(): void {
  if (offlineStatusView) {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.contentView.removeChildView(offlineStatusView);
    }
    if (!offlineStatusView.webContents.isDestroyed()) {
      offlineStatusView.webContents.close();
    }
    offlineStatusView = null;
  }
}

async function showOfflineStatusPage(): Promise<void> {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (!offlineStatusView || offlineStatusView.webContents.isDestroyed()) {
    offlineStatusView = new WebContentsView({
      webPreferences: {
        preload: PRELOAD_SHELL,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    mainWindow.contentView.addChildView(offlineStatusView);
    layoutViews();
    await offlineStatusView.webContents.loadFile(path.join(SHELL_DIR, "offline.html"), {
      query: { locale: currentLocale, theme: getResolvedTheme() },
    });
  }
  broadcastShellState();
}

function recreateWorkspaceViewForServer(server: LooperServerEntry, targetUrl: string): WebContentsView {
  if (!mainWindow) {
    throw new Error("Main window not created");
  }
  destroyOfflineStatusView();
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

  view.webContents.setWindowOpenHandler(({ url }) => handleWorkspaceWindowOpen(url));
  attachLoopbackLoginRecoveryListeners(
    view.webContents,
    server,
    targetUrl,
    defaultWorkLandingUrl(targetUrl),
  );

  workspaceView = view;
  activeWorkspacePartitionId = partitionName;
  mainWindow.contentView.addChildView(view);
  throttlingManager.register(
    "main-workspace",
    view.webContents,
    Boolean(!mainWindow.isDestroyed() && mainWindow.isVisible() && !mainWindow.isMinimized()),
  );
  layoutViews();
  return view;
}

function clearOfflineRetry(): void {
  if (offlineRetryTimer) {
    clearTimeout(offlineRetryTimer);
    offlineRetryTimer = null;
  }
}

function stopFallbackPolling(): void {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function ensureFallbackPolling(): void {
  if (IS_HEADLESS_MODE || isQuitting || pollTimer) return;
  if (mainSseClient?.isConnected()) return;
  pollTimer = setInterval(() => {
    void pollSummaryNow();
  }, POLL_INTERVAL_MS);
}

function clearTrayRefreshDebounce(): void {
  traySummaryRefreshScheduler.cancel();
  fleetPulseResyncScheduler.cancel();
}

function scheduleTraySummaryRefresh(): void {
  if (IS_HEADLESS_MODE || isQuitting) return;
  traySummaryRefreshScheduler.trigger();
}

function stopQuickAskReplyStream(): void {
  quickAskReplyStreamSeq += 1;
  const current = activeQuickAskReplyStream;
  activeQuickAskReplyStream = null;
  if (current) {
    current.abort();
  }
}

function forwardRealtimeEventToRenderers(event: DesktopRealtimeEvent): void {
  if (
    quickAskWindow &&
    !quickAskWindow.isDestroyed() &&
    !quickAskWindow.webContents.isDestroyed()
  ) {
    quickAskWindow.webContents.send("looper-shell:realtime-event", event);
  }
  if (
    fleetPopoverWindow &&
    !fleetPopoverWindow.isDestroyed() &&
    !fleetPopoverWindow.webContents.isDestroyed()
  ) {
    fleetPopoverWindow.webContents.send("looper-shell:realtime-event", event);
  }
  for (const win of popOutWindows) {
    if (!win.isDestroyed() && !win.webContents.isDestroyed()) {
      win.webContents.send("looper-desktop:realtime-event", event);
    }
  }
}

function handleM1RealtimeEvent(ev: DesktopRealtimeEvent): void {
  const server = serverStore ? getActiveServer() : null;
  const serverDisplayName = server
    ? localizeServerDisplayName(server.name, currentLocale)
    : "Looper";

  if (ev.type === "work_item.updated") {
    const parsed = parseWorkItemUpdatedEvent(ev);
    if (parsed) {
      latestNeedsYouWorkItemsTotal = parsed.needsYouCount;
      if (process.platform === "darwin" && app.dock) {
        const nextCount = getCurrentNeedsYouCount();
        app.dock.setBadge(latestSummary.reachable && nextCount > 0 ? String(nextCount) : "");
      }
      broadcastShellState();
    }
    return;
  }

  if (ev.type === "work_item.needs_you") {
    const parsed = parseWorkItemNeedsYouEvent(ev);
    if (parsed) {
      latestNeedsYouWorkItemsTotal = Math.max(latestNeedsYouWorkItemsTotal, 1);
      if (process.platform === "darwin" && app.dock) {
        const nextCount = getCurrentNeedsYouCount();
        app.dock.setBadge(latestSummary.reachable && nextCount > 0 ? String(nextCount) : "");
      }
      broadcastShellState();
      const targetHash = `#work?work_item=${encodeURIComponent(parsed.itemId)}`;
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body: tx(
          `待你拍板：${parsed.title}`,
          `Needs You: ${parsed.title}`,
        ),
        eventKind: "work_item",
        targetHash,
      });
    }
    return;
  }

  if (ev.type === "contract_gate.blocked") {
    const parsed = parseContractGateBlockedEvent(ev);
    if (parsed) {
      latestBlockedContractGates.set(parsed.packageId, {
        ...parsed,
        receivedAt: Date.now(),
      });
      if (latestBlockedContractGates.size > 20) {
        const oldestKey = latestBlockedContractGates.keys().next().value;
        if (oldestKey) latestBlockedContractGates.delete(oldestKey);
      }
      if (process.platform === "darwin" && app.dock) {
        const nextCount = getCurrentNeedsYouCount();
        app.dock.setBadge(latestSummary.reachable && nextCount > 0 ? String(nextCount) : "");
      }
      broadcastShellState();
      const reasonText =
        parsed.gateReasons.length > 0 ? ` — ${parsed.gateReasons[0]}` : "";
      const targetHash = parsed.workItemId
        ? `#work?work_item=${encodeURIComponent(parsed.workItemId)}`
        : "#work";
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body: tx(
          `契约门禁拦截 (${parsed.repo})${reasonText}`,
          `Contract gate blocked (${parsed.repo})${reasonText}`,
        ),
        eventKind: "contract_gate",
        targetHash,
      });
    }
    return;
  }

  if (ev.type === "bot_mail.updated") {
    const parsed = parseBotMailUpdatedEvent(ev);
    if (parsed && isBotMailOperatorEscalation(parsed)) {
      const targetHash = parsed.workItemId
        ? `#work?work_item=${encodeURIComponent(parsed.workItemId)}&bot_mail=${encodeURIComponent(parsed.threadId)}`
        : `#work?bot_mail=${encodeURIComponent(parsed.threadId)}`;
      const routePair =
        parsed.fromBotId && parsed.toBotId
          ? `${parsed.fromBotId} → ${parsed.toBotId}`
          : parsed.threadId;
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body: tx(
          `跨 Bot 邮件已熔断，需要人工介入 (${routePair})`,
          `Bot Mail circuit-broken — operator review needed (${routePair})`,
        ),
        eventKind: "bot_mail",
        targetHash,
      });
    }
    return;
  }

  if (ev.type === "bot_room.message") {
    const parsed = parseBotRoomMessageEvent(ev);
    if (parsed && isBotRoomOperatorEscalation(parsed)) {
      const targetHash = `#work?bot_room=${encodeURIComponent(parsed.roomId)}`;
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body: tx(
          `多 Bot 协作群已达自动轮次上限，需要人工介入 (${parsed.roomId})`,
          `Bot Group Room hit auto-round limit — operator review needed (${parsed.roomId})`,
        ),
        eventKind: "bot_mail",
        targetHash,
      });
    }
  }
}

function ensureMainSseClientStarted(resetCursor = false): void {
  if (IS_HEADLESS_MODE || isQuitting || !serverStore) return;
  if (!mainSseClient) {
    mainSseClient = new MainSseClient({
      getTarget: async () => {
        if (!serverStore) return null;
        const auth = await getActiveServerAuthParams();
        return {
          baseUrl: auth.baseUrl,
          bearerToken: auth.bearerToken,
          cookieHeader: auth.cookieHeader,
          pinnedSha256: auth.pinnedSha256,
        };
      },
      onConnectionChange: (connected) => {
        if (connected) {
          stopFallbackPolling();
        } else {
          ensureFallbackPolling();
        }
      },
      onResyncRequired: () => {
        scheduleFleetPulseResync();
        scheduleTraySummaryRefresh();
      },
      onEvent: (ev) => {
        handleM1RealtimeEvent(ev);
        if (isFleetPulseTopic(ev.type)) {
          const { shouldResync } = fleetPulseStore.ingestEvent(ev);
          if (shouldResync) {
            scheduleFleetPulseResync();
          }
        }
        if (shouldRefreshTrayForEvent(ev.type)) {
          scheduleTraySummaryRefresh();
        }
        if (shouldForwardEventToRenderers(ev.type)) {
          forwardRealtimeEventToRenderers(ev);
        }
      },
    });
  }
  if (resetCursor) {
    mainSseClient.restart(true);
  } else {
    mainSseClient.start();
  }
}

function defaultWorkLandingUrl(baseUrl: string): string {
  const parsed = new URL(baseUrl);
  return parsed.hash ? parsed.toString() : `${parsed.origin}/#work`;
}

function resetActiveServerProjection(): void {
  latestWaitingUserGates = [];
  latestWaitingUserGatesTotal = 0;
  latestAttentionTotal = null;
  latestNeedsYouWorkItems = [];
  latestNeedsYouWorkItemsTotal = 0;
  latestBotCollabSummary = null;
  latestBlockedContractGates.clear();
  latestRunningTasks = [];
  latestConsensusConcernsByTask.clear();
  lastNeedsYouCount = 0;
  lastWaitingGateKeys = new Set<string>();
  lastRunningTasksMap = new Map<string, TrayRunningTaskItem>();
  lastRunningTasksCount = 0;
  hasCompletedInitialPoll = false;
  fleetPulseStore.setOffline();
}

async function attachActiveServer(): Promise<{ loadedUrl: string; authenticated: boolean }> {
  const gen = ++activeServerGeneration;
  clearOfflineRetry();
  clearTrayRefreshDebounce();
  stopFallbackPolling();
  mainSseClient?.stop();
  stopQuickAskReplyStream();
  localAutoAuthGuard.reset();
  resetActiveServerProjection();

  const server = getActiveServer();
  let targetUrl = getEffectiveUrl(server);

  if (server.kind === "remote" && server.altUrl) {
    const selected = await selectReachableEndpoint({
      primaryUrl: server.url,
      altUrl: server.altUrl,
      pinnedSha256: server.certSha256,
      timeoutMs: 800,
    });
    if (gen !== activeServerGeneration) {
      return { loadedUrl: "", authenticated: false };
    }
    targetUrl = selected.url;
    activeServerResolvedUrls.set(server.id, targetUrl);
  }

  const landingUrl = defaultWorkLandingUrl(targetUrl);
  const view = recreateWorkspaceViewForServer(server, targetUrl);
  const partSession = session.fromPartition(`persist:looper-${server.id}`);

  if (shouldAutoAuthLocalServer(server, targetUrl)) {
    const cookieAuth = await ensureLocalSessionCookieForPartition(server, targetUrl, partSession);
    if (gen !== activeServerGeneration) {
      return { loadedUrl: "", authenticated: false };
    }
    if (cookieAuth.authenticated) {
      try {
        await view.webContents.loadURL(landingUrl);
        if (gen !== activeServerGeneration) {
          return { loadedUrl: "", authenticated: false };
        }
        await pollSummaryNow(gen);
        if (gen !== activeServerGeneration) {
          return { loadedUrl: "", authenticated: false };
        }
        ensureMainSseClientStarted(true);
        return { loadedUrl: view.webContents.getURL(), authenticated: true };
      } catch {
        // Fall through to reachability check below.
      }
    }

    const token = readOperatorToken(getActiveLocalRuntimeRoot());
    const summary = await fetchServerSummary({
      baseUrl: targetUrl,
      bearerToken: token,
      pinnedSha256: server.certSha256,
    });
    if (gen !== activeServerGeneration) {
      return { loadedUrl: "", authenticated: false };
    }
    latestSummary = summary;
    broadcastShellState();
    if (!summary.reachable) {
      await showOfflineStatusPage();
      if (gen !== activeServerGeneration) {
        return { loadedUrl: "", authenticated: false };
      }
      if (!IS_HEADLESS_MODE) {
        offlineRetryTimer = setTimeout(() => {
          if (gen === activeServerGeneration) {
            void attachActiveServer();
          }
        }, OFFLINE_RETRY_MS);
      }
      return { loadedUrl: "offline://local", authenticated: false };
    }

    try {
      await view.webContents.loadURL(landingUrl);
      if (gen !== activeServerGeneration) {
        return { loadedUrl: "", authenticated: false };
      }
      await pollSummaryNow(gen);
      if (gen !== activeServerGeneration) {
        return { loadedUrl: "", authenticated: false };
      }
      ensureMainSseClientStarted(true);
      return { loadedUrl: view.webContents.getURL(), authenticated: cookieAuth.authenticated };
    } catch {
      if (gen !== activeServerGeneration) {
        return { loadedUrl: "", authenticated: false };
      }
      await showOfflineStatusPage();
      if (!IS_HEADLESS_MODE && gen === activeServerGeneration) {
        offlineRetryTimer = setTimeout(() => {
          if (gen === activeServerGeneration) {
            void attachActiveServer();
          }
        }, OFFLINE_RETRY_MS);
      }
      return { loadedUrl: "offline://local", authenticated: false };
    }
  }

  await view.webContents.loadURL(landingUrl);
  if (gen !== activeServerGeneration) {
    return { loadedUrl: "", authenticated: false };
  }
  await pollSummaryNow(gen);
  if (gen !== activeServerGeneration) {
    return { loadedUrl: "", authenticated: false };
  }
  ensureMainSseClientStarted(true);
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

async function getActiveServerAuthParams() {
  const server = getActiveServer();
  const baseUrl = getEffectiveUrl(server);
  const bearerToken = getBearerForServer(server);
  const cookieHeader = bearerToken ? null : await getCookieHeaderForServer(server, baseUrl);
  return {
    server,
    baseUrl,
    bearerToken,
    cookieHeader,
    pinnedSha256: server.certSha256,
  };
}

function getFocusedLooperWindows(): Array<{ focused: boolean; url?: string | null; hash?: string | null }> {
  const list: Array<{ focused: boolean; url?: string | null; hash?: string | null }> = [];
  if (mainWindow && !mainWindow.isDestroyed()) {
    const url =
      workspaceView && !workspaceView.webContents.isDestroyed()
        ? workspaceView.webContents.getURL()
        : null;
    list.push({
      focused: mainWindow.isVisible() && mainWindow.isFocused(),
      url,
    });
  }
  for (const focusedPopout of popoutRegistry.getFocusedWindows()) {
    list.push(focusedPopout);
  }
  return list;
}

function getSystemIdleSecondsSafely(): number | undefined {
  try {
    const idle = powerMonitor.getSystemIdleTime();
    return typeof idle === "number" && Number.isFinite(idle) ? idle : undefined;
  } catch {
    return undefined;
  }
}

function currentPresenceSnapshot() {
  return getPresenceSnapshot(getSystemIdleSecondsSafely(), {
    lockedOrSuspended: systemLockedOrSuspended,
  });
}

function broadcastPresenceSnapshot(): void {
  const snapshot = currentPresenceSnapshot();
  if (workspaceView && !workspaceView.webContents.isDestroyed()) {
    workspaceView.webContents.send("looper-desktop:presence-changed", snapshot);
  }
  for (const win of popOutWindows) {
    if (!win.isDestroyed() && !win.webContents.isDestroyed()) {
      win.webContents.send("looper-desktop:presence-changed", snapshot);
    }
  }
}

function dispatchQuietAwareNotification(params: {
  title: string;
  body: string;
  eventKind: DesktopNotificationEventKind;
  targetHash?: string | null;
}): boolean {
  if (IS_HEADLESS_MODE || !Notification.isSupported()) {
    return false;
  }
  const suppressed = shouldSuppressForFocusedWindows({
    windows: getFocusedLooperWindows(),
    eventKind: params.eventKind,
    targetHash: params.targetHash,
    systemIdleSeconds: getSystemIdleSecondsSafely(),
  });
  if (suppressed) {
    return false;
  }
  const coalesce = notificationCoalescer.check(params.eventKind);
  if (!coalesce.allow) {
    return false;
  }
  const notif = new Notification({
    title: params.title,
    body: params.body,
  });
  notif.on("click", () => {
    navigateMainWindowToHash(params.targetHash ?? undefined);
  });
  notif.show();
  return true;
}

async function pollSummaryNow(expectedGen: number = activeServerGeneration): Promise<ServerLiveSummary> {
  const { server, baseUrl, bearerToken, cookieHeader, pinnedSha256 } = await getActiveServerAuthParams();
  const auth: ServerAuthParams = { baseUrl, bearerToken, cookieHeader, pinnedSha256 };
  const summary = await fetchServerSummary({
    baseUrl,
    bearerToken,
    cookieHeader,
    pinnedSha256,
  });
  if (expectedGen !== activeServerGeneration || getActiveServer().id !== server.id) {
    return summary;
  }

  const previousNeedsYou = lastNeedsYouCount;
  const previousGateKeys = lastWaitingGateKeys;
  const previousRunningMap = lastRunningTasksMap;
  const previousRunningCount = lastRunningTasksCount;

  if (summary.reachable) {
    const [gatesResult, attentionCount, runningTasks, fleetPulse, workItemsRes, botCollabRes] =
      await Promise.all([
        fetchWaitingUserGates({
          baseUrl,
          bearerToken,
          cookieHeader,
          pinnedSha256,
          limit: 10,
        }),
        fetchAttentionCountIfEnabled({
          baseUrl,
          bearerToken,
          cookieHeader,
          pinnedSha256,
        }),
        fetchRunningTasksForTray(auth, 8),
        fetchFleetPulseSnapshot({ ...auth, limit: 30 }),
        listWorkItems({ ...auth, needsYouOnly: true, limit: 10 }).catch(() => ({
          supported: false,
          items: [] as WorkItem[],
          total: 0,
          nextCursor: null,
        })),
        fetchBotCollabSummary(auth, { limit: 12 }).catch(() => null),
      ]);
    if (expectedGen !== activeServerGeneration || getActiveServer().id !== server.id) {
      return summary;
    }
    latestSummary = summary;
    latestWaitingUserGates = gatesResult.gates;
    latestWaitingUserGatesTotal = gatesResult.total;
    latestAttentionTotal = attentionCount;
    latestRunningTasks = runningTasks;
    latestNeedsYouWorkItems = workItemsRes.supported ? workItemsRes.items : [];
    latestNeedsYouWorkItemsTotal = workItemsRes.supported ? workItemsRes.total : 0;
    latestBotCollabSummary = botCollabRes && botCollabRes.ok ? botCollabRes : null;
    if (fleetPulse) {
      fleetPulseStore.applySnapshot(fleetPulse);
    }
    const activeTaskIds = new Set(runningTasks.map((t) => t.taskId));
    for (const tid of latestConsensusConcernsByTask.keys()) {
      if (!activeTaskIds.has(tid)) {
        latestConsensusConcernsByTask.delete(tid);
      }
    }
  } else {
    latestSummary = summary;
    latestWaitingUserGates = [];
    latestWaitingUserGatesTotal = 0;
    latestAttentionTotal = null;
    latestNeedsYouWorkItems = [];
    latestNeedsYouWorkItemsTotal = 0;
    latestBotCollabSummary = null;
    latestBlockedContractGates.clear();
    latestRunningTasks = [];
    latestConsensusConcernsByTask.clear();
    fleetPulseStore.setOffline();
  }

  const nextNeedsYou = getCurrentNeedsYouCount();
  const nextGateKeys = new Set(latestWaitingUserGates.map((g) => `${g.taskId}/${g.step}`));
  const newlyAddedGates = latestWaitingUserGates.filter(
    (g) => !previousGateKeys.has(`${g.taskId}/${g.step}`),
  );
  const nextRunningMap = new Map<string, TrayRunningTaskItem>();
  for (const t of latestRunningTasks) {
    nextRunningMap.set(t.taskId, t);
  }
  const newlyAddedGateTaskIds = new Set(newlyAddedGates.map((g) => g.taskId));
  const finishedTasks =
    hasCompletedInitialPoll &&
    summary.reachable &&
    previousRunningCount > summary.runningTasks &&
    previousRunningMap.size <= 8
      ? [...previousRunningMap.values()].filter(
          (t) => !nextRunningMap.has(t.taskId) && !newlyAddedGateTaskIds.has(t.taskId),
        )
      : [];

  lastNeedsYouCount = nextNeedsYou;
  lastWaitingGateKeys = nextGateKeys;
  lastRunningTasksMap = nextRunningMap;
  lastRunningTasksCount = summary.reachable ? summary.runningTasks : 0;
  hasCompletedInitialPoll = true;

  if (!IS_HEADLESS_MODE && server.kind === "local") {
    try {
      const ds = await desktopServiceManager.status();
      latestDesktopServiceRunning = ds.running;
    } catch {
      latestDesktopServiceRunning = false;
    }
  }

  if (process.platform === "darwin" && app.dock) {
    app.dock.setBadge(summary.reachable && nextNeedsYou > 0 ? String(nextNeedsYou) : "");
  }

  if (summary.reachable) {
    const serverDisplayName = localizeServerDisplayName(server.name, currentLocale);
    if (newlyAddedGates.length > 0 && previousNeedsYou >= 0) {
      const firstGate = newlyAddedGates[0];
      const targetHash =
        newlyAddedGates.length === 1
          ? `#tasks/${encodeURIComponent(firstGate.taskId)}`
          : "#gates";
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body:
          newlyAddedGates.length === 1
            ? tx(
                `待确认门禁：${firstGate.taskName} — ${firstGate.topic}`,
                `Gate waiting: ${firstGate.taskName} — ${firstGate.topic}`,
              )
            : tx(
                `${newlyAddedGates.length} 个新门禁等待你的输入（共 ${latestWaitingUserGatesTotal} 个）。`,
                `${newlyAddedGates.length} new gates waiting for your input (${latestWaitingUserGatesTotal} total).`,
              ),
        eventKind: "gate",
        targetHash,
      });
    } else if (nextNeedsYou > previousNeedsYou) {
      const diff = nextNeedsYou - previousNeedsYou;
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body:
          diff === 1
            ? tx(
                `有 1 项需要你关注（共 ${nextNeedsYou} 项）。`,
                `1 item needs your attention (${nextNeedsYou} total).`,
              )
            : tx(
                `有 ${diff} 项需要你关注（共 ${nextNeedsYou} 项）。`,
                `${diff} items need your attention (${nextNeedsYou} total).`,
              ),
        eventKind: "attention",
        targetHash: "#work",
      });
    } else if (finishedTasks.length > 0) {
      const firstFinished = finishedTasks[0];
      dispatchQuietAwareNotification({
        title: `Looper · ${serverDisplayName}`,
        body:
          finishedTasks.length === 1
            ? tx(
                `任务状态更新：${firstFinished.name}`,
                `Task finished: ${firstFinished.name}`,
              )
            : tx(
                `${finishedTasks.length} 个运行中任务已结束。`,
                `${finishedTasks.length} running tasks finished.`,
              ),
        eventKind: "task",
        targetHash:
          finishedTasks.length === 1
            ? `#tasks/${encodeURIComponent(firstFinished.taskId)}`
            : "#work",
      });
    }
  }

  broadcastShellState();
  return summary;
}

function normalizeNavHash(raw?: string | null): string {
  if (!raw) return "";
  const cleaned = raw.replace(/[\r\n]/g, "").trim();
  if (!cleaned) return "";
  const withoutLeadingSlash = cleaned.startsWith("/") ? cleaned.slice(1) : cleaned;
  return withoutLeadingSlash.startsWith("#") ? withoutLeadingSlash : `#${withoutLeadingSlash}`;
}

function navigateMainWindowToHash(hash?: string): void {
  showAndFocusMainWindow();
  const normalized = normalizeNavHash(hash);
  if (!normalized || !workspaceView || workspaceView.webContents.isDestroyed()) {
    return;
  }
  const server = getActiveServer();
  const targetOrigin = new URL(getEffectiveUrl(server)).origin;
  const currentUrl = workspaceView.webContents.getURL();
  try {
    if (currentUrl && new URL(currentUrl).origin === targetOrigin) {
      void workspaceView.webContents.executeJavaScript(
        `window.location.hash = ${JSON.stringify(normalized)};`,
      );
      return;
    }
  } catch {
    // Fall through to full loadURL
  }
  void workspaceView.webContents.loadURL(`${targetOrigin}/${normalized}`);
}

function getPopoutBoundsStore(): PopoutBoundsStore {
  if (!popoutBoundsStore) {
    const filePath = IS_HEADLESS_MODE
      ? path.join(os.tmpdir(), `looper-desktop-popout-bounds-${process.pid}.json`)
      : path.join(app.getPath("userData"), "popout-bounds.json");
    popoutBoundsStore = new PopoutBoundsStore(filePath);
  }
  return popoutBoundsStore;
}

function isAuthorizedWorkspaceSender(sender: Electron.WebContents): boolean {
  if (
    workspaceView &&
    !workspaceView.webContents.isDestroyed() &&
    sender.id === workspaceView.webContents.id
  ) {
    return true;
  }
  for (const win of popOutWindows) {
    if (!win.isDestroyed() && !win.webContents.isDestroyed() && sender.id === win.webContents.id) {
      return true;
    }
  }
  return false;
}

function handleWorkspaceWindowOpen(url: string): { action: "deny" } {
  try {
    const server = getActiveServer();
    const activeOrigin = new URL(getEffectiveUrl(server)).origin;
    const popout = isSameOriginPopoutUrl(url, activeOrigin);
    if (popout) {
      void openRegisteredPopoutWindow({
        key: popout.key,
        routeHash: popout.routeHash,
      });
      return { action: "deny" };
    }
  } catch {
    // Fall through to external link handler
  }
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      void shell.openExternal(url);
    }
  } catch {
    // Ignore malformed URLs
  }
  return { action: "deny" };
}

function getPopoutOpenWindowsStore(): PopoutOpenWindowsStore {
  if (!popoutOpenWindowsStore) {
    popoutOpenWindowsStore = new PopoutOpenWindowsStore(
      path.join(app.getPath("userData"), "popout-windows.json"),
    );
  }
  return popoutOpenWindowsStore;
}

function persistOpenPopoutWindowsSnapshot(): void {
  if (IS_HEADLESS_MODE) return;
  try {
    const snapshot: PersistedOpenPopoutWindow[] = [];
    for (const entry of popoutRegistry.list()) {
      const win = popOutWindowById.get(entry.windowId);
      if (!win || win.isDestroyed()) continue;
      const bounds = win.getBounds();
      snapshot.push({
        key: entry.key,
        routeHash: entry.routeHash,
        title: win.getTitle() || undefined,
        bounds: {
          x: bounds.x,
          y: bounds.y,
          width: bounds.width,
          height: bounds.height,
        },
      });
    }
    const activeServerId = serverStore ? serverStore.getActive().id : undefined;
    getPopoutOpenWindowsStore().save(snapshot, activeServerId);
  } catch {
    // Non-fatal if userData is unwritable
  }
}

async function restorePersistedPopoutWindows(): Promise<void> {
  if (IS_HEADLESS_MODE || isQuitting || hasRestoredPopoutsOnLaunch || !serverStore) return;
  hasRestoredPopoutsOnLaunch = true;
  try {
    const activeServerId = serverStore.getActive().id;
    const displays = screen.getAllDisplays().map((d) => d.workArea);
    const saved = getPopoutOpenWindowsStore().load(displays, activeServerId);
    for (const item of saved) {
      if (isQuitting) break;
      await openRegisteredPopoutWindow({
        key: item.key,
        routeHash: item.routeHash,
        title: item.title,
        initialBounds: item.bounds,
      });
    }
  } catch {
    // Non-fatal if persisted popout list cannot be restored
  }
}

function flushPopoutBoundsForWindow(windowId: number, key: string, win: BrowserWindow): void {
  const timer = popoutBoundsSaveTimers.get(windowId);
  if (timer) {
    clearTimeout(timer);
    popoutBoundsSaveTimers.delete(windowId);
  }
  if (IS_HEADLESS_MODE || win.isDestroyed() || win.isMinimized() || win.isMaximized()) {
    return;
  }
  try {
    const bounds = win.getBounds();
    getPopoutBoundsStore().set(key, {
      x: bounds.x,
      y: bounds.y,
      width: bounds.width,
      height: bounds.height,
    });
    if (!isQuitting) {
      persistOpenPopoutWindowsSnapshot();
    }
  } catch {
    // Non-fatal if userData is unwritable
  }
}

function schedulePopoutBoundsSave(windowId: number, key: string, win: BrowserWindow): void {
  if (IS_HEADLESS_MODE || win.isDestroyed() || win.isMinimized() || win.isMaximized()) {
    return;
  }
  const existingTimer = popoutBoundsSaveTimers.get(windowId);
  if (existingTimer) {
    clearTimeout(existingTimer);
  }
  const timer = setTimeout(() => {
    popoutBoundsSaveTimers.delete(windowId);
    flushPopoutBoundsForWindow(windowId, key, win);
  }, WINDOW_STATE_SAVE_DEBOUNCE_MS);
  popoutBoundsSaveTimers.set(windowId, timer);
}

async function openRegisteredPopoutWindow(options: {
  key: string;
  routeHash: string;
  title?: string;
  initialBounds?: PopoutBounds;
}): Promise<{ ok: boolean; reused?: boolean; windowId?: number; error?: string }> {
  try {
    const key = options.key.trim()
      ? normalizePopoutKey(options.key)
      : derivePopoutKeyFromHash(options.routeHash);
    const server = getActiveServer();
    const targetUrl = getEffectiveUrl(server);
    const partitionName = `persist:looper-${server.id}`;
    configureServerPartition(server, targetUrl);

    const fullUrl = buildPopoutUrl(targetUrl, options.routeHash);
    if (!fullUrl) {
      return { ok: false, error: "Invalid or cross-origin pop-out URL" };
    }
    const normalizedHash = extractHashFromUrl(fullUrl) || "#work";

    const existing = popoutRegistry.findByKey(key);
    if (existing) {
      const existingWin = popOutWindowById.get(existing.windowId);
      if (existingWin && !existingWin.isDestroyed()) {
        if (existingWin.isMinimized()) {
          existingWin.restore();
        }
        existingWin.show();
        existingWin.focus();
        if (options.title?.trim()) {
          existingWin.setTitle(options.title.trim());
        }
        if (existing.routeHash !== normalizedHash && !existingWin.webContents.isDestroyed()) {
          try {
            const currentUrl = existingWin.webContents.getURL();
            if (currentUrl && new URL(currentUrl).origin === new URL(fullUrl).origin) {
              await existingWin.webContents.executeJavaScript(
                `window.location.hash = ${JSON.stringify(normalizedHash)};`,
              );
            } else {
              await existingWin.loadURL(fullUrl);
            }
          } catch {
            await existingWin.loadURL(fullUrl);
          }
          popoutRegistry.updateRouteHash(existingWin.id, normalizedHash);
        }
        popoutRegistry.updateVisibility(existingWin.id, true);
        popoutRegistry.updateFocus(existingWin.id, true);
        return { ok: true, reused: true, windowId: existingWin.id };
      }
      popoutRegistry.unregisterByKey(key);
    }

    const displays = screen.getAllDisplays().map((d) => d.workArea);
    const restored = options.initialBounds ?? getPopoutBoundsStore().get(key, displays);
    let width = restored.width;
    let height = restored.height;
    let x = restored.x;
    let y = restored.y;

    if (x === undefined || y === undefined) {
      const cascadeOffset = (popOutWindows.size % 6) * 28;
      const cursorDisplay = screen.getDisplayNearestPoint(screen.getCursorScreenPoint());
      width = Math.min(width, cursorDisplay.workArea.width);
      height = Math.min(height, cursorDisplay.workArea.height);
      const maxX = cursorDisplay.workArea.x + Math.max(0, cursorDisplay.workArea.width - width);
      const maxY = cursorDisplay.workArea.y + Math.max(0, cursorDisplay.workArea.height - height);
      x = Math.min(
        maxX,
        Math.round(
          cursorDisplay.workArea.x + Math.max(0, (cursorDisplay.workArea.width - width) / 2) + cascadeOffset,
        ),
      );
      y = Math.min(
        maxY,
        Math.round(
          cursorDisplay.workArea.y + Math.max(0, (cursorDisplay.workArea.height - height) / 2) + cascadeOffset,
        ),
      );
    }

    const win = new BrowserWindow({
      width,
      height,
      minWidth: MIN_POPOUT_WIDTH,
      minHeight: MIN_POPOUT_HEIGHT,
      x,
      y,
      backgroundColor: getShellBgColor(),
      title: options.title?.trim() || `Looper · ${localizeServerDisplayName(server.name, currentLocale)}`,
      titleBarStyle: process.platform === "darwin" ? "hiddenInset" : "default",
      webPreferences: {
        partition: partitionName,
        preload: PRELOAD_WORKSPACE,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });

    const windowId = win.id;
    win.webContents.setWindowOpenHandler(({ url }) => handleWorkspaceWindowOpen(url));

    popOutWindows.add(win);
    popOutWindowById.set(windowId, win);
    const throttlingId = `popout-${windowId}`;
    throttlingManager.register(throttlingId, win.webContents, win.isVisible() && !win.isMinimized());
    popoutRegistry.register({
      windowId,
      key,
      routeHash: normalizedHash,
      focused: win.isFocused(),
      visible: win.isVisible(),
    });
    if (!isQuitting) {
      persistOpenPopoutWindowsSnapshot();
    }

    win.on("focus", () => {
      popoutRegistry.updateFocus(windowId, true);
    });
    win.on("blur", () => {
      popoutRegistry.updateFocus(windowId, false);
    });
    win.on("show", () => {
      popoutRegistry.updateVisibility(windowId, true);
      throttlingManager.setVisible(throttlingId, true);
    });
    win.on("restore", () => {
      popoutRegistry.updateVisibility(windowId, true);
      throttlingManager.setVisible(throttlingId, true);
    });
    win.on("hide", () => {
      popoutRegistry.updateVisibility(windowId, false);
      throttlingManager.setVisible(throttlingId, false);
    });
    win.on("minimize", () => {
      popoutRegistry.updateVisibility(windowId, false);
      throttlingManager.setVisible(throttlingId, false);
    });
    win.on("move", () => {
      schedulePopoutBoundsSave(windowId, key, win);
    });
    win.on("resize", () => {
      schedulePopoutBoundsSave(windowId, key, win);
    });
    win.webContents.on("did-navigate-in-page", (_ev, navUrl) => {
      const nextHash = extractHashFromUrl(navUrl);
      if (nextHash) {
        popoutRegistry.updateRouteHash(windowId, nextHash);
        if (!isQuitting) {
          persistOpenPopoutWindowsSnapshot();
        }
      }
    });
    win.webContents.on("did-finish-load", () => {
      if (!win.isDestroyed()) {
        popoutRegistry.updateFocus(windowId, win.isFocused());
        popoutRegistry.updateVisibility(windowId, win.isVisible());
      }
    });
    win.on("close", () => {
      flushPopoutBoundsForWindow(windowId, key, win);
    });
    win.on("closed", () => {
      const pending = popoutBoundsSaveTimers.get(windowId);
      if (pending) {
        clearTimeout(pending);
        popoutBoundsSaveTimers.delete(windowId);
      }
      throttlingManager.unregister(throttlingId);
      popOutWindows.delete(win);
      popOutWindowById.delete(windowId);
      popoutRegistry.unregisterByWindowId(windowId);
      if (!isQuitting) {
        persistOpenPopoutWindowsSnapshot();
      }
    });

    attachLoopbackLoginRecoveryListeners(win.webContents, server, targetUrl, fullUrl);

    if (shouldAutoAuthLocalServer(server, targetUrl)) {
      const existingCookies = await getCookieHeaderForServer(server, targetUrl);
      if (!existingCookies) {
        const partSession = session.fromPartition(`persist:looper-${server.id}`);
        await ensureLocalSessionCookieForPartition(server, targetUrl, partSession);
      }
    }

    await win.loadURL(fullUrl);
    return { ok: true, reused: false, windowId };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

async function openPopOutWindow(options?: {
  hash?: string;
  title?: string;
}): Promise<{ ok: boolean; windowId?: number; error?: string }> {
  try {
    const server = getActiveServer();
    const targetUrl = getEffectiveUrl(server);
    const origin = new URL(targetUrl).origin;

    let normalizedHash = normalizeNavHash(options?.hash);
    if (!normalizedHash && workspaceView && !workspaceView.webContents.isDestroyed()) {
      const currentUrl = workspaceView.webContents.getURL();
      try {
        if (currentUrl && new URL(currentUrl).origin === origin) {
          normalizedHash = normalizeNavHash(extractHashFromUrl(currentUrl));
        }
      } catch {
        // Ignore malformed current URL
      }
    }

    const routeHash = normalizedHash || "#work";
    const key = options?.hash
      ? normalizePopoutKey(routeHash.replace(/^#\/?/, "").replace(/\//g, ":"))
      : `popout:${Date.now()}`;
    const res = await openRegisteredPopoutWindow({
      key,
      routeHash,
      title: options?.title,
    });
    return { ok: res.ok, windowId: res.windowId, error: res.error };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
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

function positionQuickAskWindow(win: BrowserWindow, height: number): void {
  const clampedHeight = Math.round(
    Math.min(Math.max(height, QUICK_ASK_MIN_HEIGHT), QUICK_ASK_MAX_HEIGHT),
  );
  const cursorPoint = screen.getCursorScreenPoint();
  const display = screen.getDisplayNearestPoint(cursorPoint);
  const width = Math.min(QUICK_ASK_WIDTH, display.workArea.width);
  const x = Math.round(display.workArea.x + (display.workArea.width - width) / 2);
  const preferredY = Math.round(display.workArea.y + display.workArea.height * 0.2);
  const maxY = display.workArea.y + Math.max(0, display.workArea.height - clampedHeight);
  const y = Math.min(preferredY, maxY);
  win.setBounds({ x, y, width, height: clampedHeight }, false);
}

function resizeQuickAskWindow(desiredHeight: number): void {
  if (!quickAskWindow || quickAskWindow.isDestroyed()) return;
  const clampedHeight = Math.round(
    Math.min(Math.max(desiredHeight, QUICK_ASK_MIN_HEIGHT), QUICK_ASK_MAX_HEIGHT),
  );
  const bounds = quickAskWindow.getBounds();
  const display = screen.getDisplayMatching(bounds);
  const maxHeight = Math.min(QUICK_ASK_MAX_HEIGHT, display.workArea.height);
  const finalHeight = Math.min(clampedHeight, maxHeight);
  const maxY = display.workArea.y + Math.max(0, display.workArea.height - finalHeight);
  const nextY = Math.min(bounds.y, maxY);
  if (bounds.height !== finalHeight || bounds.y !== nextY) {
    quickAskWindow.setBounds(
      {
        x: bounds.x,
        y: nextY,
        width: bounds.width,
        height: finalHeight,
      },
      false,
    );
  }
}

function showOrCreateQuickAskWindow(): void {
  if (quickAskWindow && !quickAskWindow.isDestroyed()) {
    positionQuickAskWindow(quickAskWindow, quickAskWindow.getBounds().height);
    quickAskWindow.show();
    quickAskWindow.focus();
    quickAskWindow.webContents.send("looper-shell:quick-ask-shown");
    return;
  }

  const cursorPoint = screen.getCursorScreenPoint();
  const display = screen.getDisplayNearestPoint(cursorPoint);
  const width = Math.min(QUICK_ASK_WIDTH, display.workArea.width);
  const height = QUICK_ASK_INITIAL_HEIGHT;
  const x = Math.round(display.workArea.x + (display.workArea.width - width) / 2);
  const y = Math.round(display.workArea.y + display.workArea.height * 0.2);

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

  quickAskWindow.on("hide", () => {
    stopQuickAskReplyStream();
    pendingQuickAskFrontmostApp = null;
    if (quickAskWindow && !quickAskWindow.isDestroyed() && !quickAskWindow.webContents.isDestroyed()) {
      quickAskWindow.webContents.send("looper-shell:quick-ask-hidden");
    }
  });
  quickAskWindow.on("blur", () => {
    if (quickAskWindow && !quickAskWindow.isDestroyed()) {
      quickAskWindow.hide();
    }
  });
  quickAskWindow.on("closed", () => {
    stopQuickAskReplyStream();
    pendingQuickAskFrontmostApp = null;
    quickAskWindow = null;
  });

  void quickAskWindow.loadFile(path.join(SHELL_DIR, "quick-ask.html"));
}

function openQuickAskWindow(): void {
  if (quickAskWindow && !quickAskWindow.isDestroyed() && quickAskWindow.isVisible()) {
    quickAskOpenSeq += 1;
    pendingQuickAskFrontmostApp = null;
    quickAskWindow.hide();
    return;
  }

  const seq = ++quickAskOpenSeq;
  if (IS_HEADLESS_MODE) {
    pendingQuickAskFrontmostApp = null;
    showOrCreateQuickAskWindow();
    return;
  }

  // Capture the foreground non-Looper app once right before showing Quick Ask
  // so macOS does not report Looper itself once the floating window takes focus.
  // Use a tight 300ms budget so Option+Space stays snappy even if osascript lags.
  void (async () => {
    const frontmost = await readMacFrontmostApp({ timeoutMs: 300 });
    if (seq !== quickAskOpenSeq) {
      return;
    }
    pendingQuickAskFrontmostApp = frontmost.appName ? frontmost : null;
    showOrCreateQuickAskWindow();
  })();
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
    title: tx("添加或配对 Looper 服务器", "Add or Pair Looper Server"),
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

function closeShortcutsPopover(): void {
  if (shortcutsWindow && !shortcutsWindow.isDestroyed()) {
    lastShortcutsWindowClosedAt = Date.now();
    shortcutsWindow.close();
  }
}

function openShortcutsPopover(anchor?: { x: number; y: number }): void {
  if (shortcutsWindow && !shortcutsWindow.isDestroyed()) {
    closeShortcutsPopover();
    return;
  }
  if (anchor && Date.now() - lastShortcutsWindowClosedAt < 220) {
    return;
  }

  let targetX: number | undefined;
  let targetY: number | undefined;
  if (mainWindow && !mainWindow.isDestroyed()) {
    const winBounds = mainWindow.getBounds();
    const display = screen.getDisplayMatching(winBounds);
    const workArea = display.workArea;
    const rawX =
      anchor && Number.isFinite(anchor.x)
        ? winBounds.x + Math.round(anchor.x) - SHORTCUTS_POPOVER_WIDTH
        : winBounds.x + Math.max(12, winBounds.width - SHORTCUTS_POPOVER_WIDTH - 24);
    const rawY =
      anchor && Number.isFinite(anchor.y)
        ? winBounds.y + Math.round(anchor.y)
        : winBounds.y + CHROME_HEIGHT + 8;

    const minX = workArea.x + 8;
    const maxX = Math.max(minX, workArea.x + workArea.width - SHORTCUTS_POPOVER_WIDTH - 8);
    const minY = workArea.y + 8;
    const maxY = Math.max(minY, workArea.y + workArea.height - SHORTCUTS_POPOVER_HEIGHT - 8);
    targetX = Math.min(Math.max(rawX, minX), maxX);
    targetY = Math.min(Math.max(rawY, minY), maxY);
  }

  shortcutsWindow = new BrowserWindow({
    x: targetX,
    y: targetY,
    width: SHORTCUTS_POPOVER_WIDTH,
    height: SHORTCUTS_POPOVER_HEIGHT,
    frame: false,
    resizable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    backgroundColor: getShellBgColor(),
    title: tx("全局快捷键", "Global Shortcuts"),
    webPreferences: {
      preload: PRELOAD_SHELL,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  shortcutsWindow.on("blur", () => {
    closeShortcutsPopover();
  });
  shortcutsWindow.on("closed", () => {
    shortcutsWindow = null;
  });
  void shortcutsWindow.loadFile(path.join(SHELL_DIR, "shortcuts.html"));
}

function closeFleetPopover(): void {
  if (fleetPopoverWindow && !fleetPopoverWindow.isDestroyed()) {
    lastFleetPopoverClosedAt = Date.now();
    fleetPopoverWindow.close();
  }
}

function openFleetPopover(anchor?: { x: number; y: number }): void {
  if (fleetPopoverWindow && !fleetPopoverWindow.isDestroyed()) {
    closeFleetPopover();
    return;
  }
  if (anchor && Date.now() - lastFleetPopoverClosedAt < 220) {
    return;
  }

  let targetX: number | undefined;
  let targetY: number | undefined;
  if (mainWindow && !mainWindow.isDestroyed()) {
    const winBounds = mainWindow.getBounds();
    const display = screen.getDisplayMatching(winBounds);
    const workArea = display.workArea;
    const rawX =
      anchor && Number.isFinite(anchor.x)
        ? winBounds.x + Math.round(anchor.x)
        : winBounds.x + 120;
    const rawY =
      anchor && Number.isFinite(anchor.y)
        ? winBounds.y + Math.round(anchor.y)
        : winBounds.y + CHROME_HEIGHT + 8;

    const minX = workArea.x + 8;
    const maxX = Math.max(minX, workArea.x + workArea.width - FLEET_POPOVER_WIDTH - 8);
    const minY = workArea.y + 8;
    const maxY = Math.max(minY, workArea.y + workArea.height - FLEET_POPOVER_HEIGHT - 8);
    targetX = Math.min(Math.max(rawX, minX), maxX);
    targetY = Math.min(Math.max(rawY, minY), maxY);
  }

  fleetPopoverWindow = new BrowserWindow({
    x: targetX,
    y: targetY,
    width: FLEET_POPOVER_WIDTH,
    height: FLEET_POPOVER_HEIGHT,
    frame: false,
    resizable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    backgroundColor: getShellBgColor(),
    title: tx("多工作区 · Bot 会话与 Worker", "Workspaces · Bot Sessions & Workers"),
    webPreferences: {
      preload: PRELOAD_SHELL,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  fleetPopoverWindow.on("blur", () => {
    closeFleetPopover();
  });
  fleetPopoverWindow.on("closed", () => {
    fleetPopoverWindow = null;
  });
  void fleetPopoverWindow.loadFile(path.join(SHELL_DIR, "fleet-popover.html"));
}

async function openWorktreeIdeForLocalServer(
  dirPath: string,
  appId?: WorktreeAppId,
): Promise<{ ok: boolean; error?: string }> {
  const active = getActiveServer();
  if (active.kind !== "local") {
    return {
      ok: false,
      error: tx(
        "仅本地 Looper 服务器支持打开本地 IDE 目录",
        "Opening local directories is only available on the Local Looper server",
      ),
    };
  }
  try {
    const installed = detectInstalledApps();
    const chosen = pickPreferredIdeApp(installed, appId ?? preferredIdeApp);
    await openWorktreeInApp(dirPath, chosen?.id ?? "finder");
    return { ok: true };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

async function openWorktreeTerminalForLocalServer(input: {
  dirPath: string;
  appId?: WorktreeAppId;
  key?: string;
  mode?: "external" | "builtin";
  routeHash?: string;
}): Promise<{ ok: boolean; sessionId?: string; error?: string }> {
  const active = getActiveServer();
  if (active.kind !== "local") {
    return {
      ok: false,
      error: tx(
        "仅本地 Looper 服务器支持打开本地终端",
        "Opening local terminals is only available on the Local Looper server",
      ),
    };
  }
  try {
    if (input.mode === "builtin" && sharedTerminalManager) {
      const info = sharedTerminalManager.open(input.dirPath, {
        key: input.key || `cwd:${input.dirPath}`,
        reuse: true,
      });
      if (input.routeHash) {
        navigateMainWindowToHash(input.routeHash);
      }
      return { ok: true, sessionId: info.sessionId };
    }
    const installed = detectInstalledApps();
    const chosen = pickPreferredTerminalApp(installed, input.appId);
    if (chosen) {
      await openWorktreeInApp(input.dirPath, chosen.id);
      return { ok: true };
    }
    if (sharedTerminalManager) {
      const info = sharedTerminalManager.open(input.dirPath, {
        key: input.key || `cwd:${input.dirPath}`,
        reuse: true,
      });
      if (input.routeHash) {
        navigateMainWindowToHash(input.routeHash);
      }
      return { ok: true, sessionId: info.sessionId };
    }
    return {
      ok: false,
      error: tx("未检测到可用的本地终端应用", "No local terminal application detected"),
    };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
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
        tx(`当前版本：v${result.currentVersion}`, `Current version: v${result.currentVersion}`),
        tx(`最新版本：v${result.latestVersion}`, `Latest version: v${result.latestVersion}`),
      ];
      if (notesPreview) {
        detailLines.push("", notesPreview);
      }
      const choice = await showMessageDialog({
        type: "info",
        title: tx("发现新版本", "Update Available"),
        message: tx(`Looper v${result.latestVersion} 已发布`, `Looper v${result.latestVersion} is available`),
        detail: detailLines.join("\n"),
        buttons: [tx("前往发布页", "Open Release Page"), tx("稍后再说", "Later")],
        defaultId: 0,
        cancelId: 1,
      });
      if (choice.response === 0 && isTrustedReleaseUrl(result.releaseUrl)) {
        void shell.openExternal(result.releaseUrl);
      }
    } else {
      await showMessageDialog({
        type: "info",
        title: tx("检查更新", "Check for Updates"),
        message: tx("当前已是最新版本", "You are up to date"),
        detail: tx(
          `当前版本：v${result.currentVersion}（最新发布：v${result.latestVersion}）`,
          `Current version: v${result.currentVersion} (latest release: v${result.latestVersion})`,
        ),
        buttons: [tx("好", "OK")],
        defaultId: 0,
      });
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    await showMessageDialog({
      type: "warning",
      title: tx("检查更新失败", "Update Check Failed"),
      message: tx("暂时无法获取最新版本信息", "Unable to check for the latest release right now"),
      detail: message,
      buttons: [tx("好", "OK")],
      defaultId: 0,
    });
  } finally {
    isCheckingUpdates = false;
  }
}

function executeTrayAction(action: TrayMenuAction): void {
  switch (action.type) {
    case "open-workbench":
      navigateMainWindowToHash(action.hash);
      return;
    case "open-popout":
      void openRegisteredPopoutWindow({
        key: derivePopoutKeyFromHash(action.hash),
        routeHash: action.hash,
        title: action.title,
      });
      return;
    case "open-worktree-ide":
      void openWorktreeIdeForLocalServer(action.dirPath, action.appId);
      return;
    case "open-worktree-terminal":
      void openWorktreeTerminalForLocalServer({
        dirPath: action.dirPath,
        appId: action.appId,
        key: action.key,
        routeHash: action.routeHash,
      });
      return;
    case "open-quick-ask":
      openQuickAskWindow();
      return;
    case "open-gate":
      navigateMainWindowToHash(action.hash);
      return;
    case "answer-work-item":
      void (async () => {
        try {
          const auth = await getActiveServerAuthParams();
          await answerWorkItem({
            ...auth,
            itemId: action.itemId,
            answers: [{ askId: action.askId, selected: [action.selectedKey] }],
            expectedVersion: action.expectedVersion,
            via: "desktop",
          });
          await pollSummaryNow();
        } catch {
          navigateMainWindowToHash(`#work?work_item=${encodeURIComponent(action.itemId)}`);
        }
      })();
      return;
    case "approve-gate":
      void (async () => {
        try {
          const auth = await getActiveServerAuthParams();
          await replyToGate({
            ...auth,
            taskId: action.taskId,
            step: action.step,
            text: action.text,
            agendaItemId: action.agendaItemId,
            option: action.option,
          });
          await pollSummaryNow();
        } catch {
          // If direct reply failed (e.g. gate state changed), open the gate in Looper.
          navigateMainWindowToHash(`#tasks/${encodeURIComponent(action.taskId)}`);
        }
      })();
      return;
    case "reject-gate":
      void (async () => {
        try {
          const auth = await getActiveServerAuthParams();
          await replyToGate({
            ...auth,
            taskId: action.taskId,
            step: action.step,
            text: action.text,
            agendaItemId: action.agendaItemId,
            option: action.option,
          });
          await pollSummaryNow();
        } catch {
          // If direct rejection failed (e.g. gate state changed), open the gate in Looper.
          navigateMainWindowToHash(`#tasks/${encodeURIComponent(action.taskId)}`);
        }
      })();
      return;
    case "stop-task":
      void (async () => {
        try {
          const auth = await getActiveServerAuthParams();
          await stopTaskById(auth, action.taskId);
          await pollSummaryNow();
        } catch {
          navigateMainWindowToHash(`#work/task/${encodeURIComponent(action.taskId)}`);
        }
      })();
      return;
    case "switch-server":
      if (serverStore) {
        serverStore.setActive(action.serverId);
        void attachActiveServer();
      }
      return;
    case "open-pair-dialog":
      openPairDialog();
      return;
    case "service-action":
      if (standaloneEngine?.isAvailable() && standaloneEngine.getState().mode === "standalone") {
        void standaloneEngine.restartEngine().then(() => attachActiveServer()).catch(() => {});
      } else {
        void runLooperServiceAction(action.action).then(() => attachActiveServer());
      }
      return;
    case "open-serve-log":
      void shell.openPath(resolveServeLogPath(getActiveLocalRuntimeRoot()));
      return;
    case "toggle-desktop-service": {
      const op = latestDesktopServiceRunning
        ? desktopServiceManager.stop()
        : desktopServiceManager.start();
      void op.then((res) => {
        latestDesktopServiceRunning = res.running;
        updateTrayMenu();
      });
      return;
    }
    case "refresh-desktop-service":
      void desktopServiceManager.status().then((st) => {
        latestDesktopServiceRunning = st.running;
        updateTrayMenu();
      });
      return;
    case "set-locale":
      applyDesktopLocale(action.locale, {
        persistPath: getAppearanceFilePath(),
        syncWorkspace: true,
      });
      return;
    case "check-updates":
      void handleCheckForUpdates();
      return;
    case "quit":
      isQuitting = true;
      app.quit();
      return;
  }
}

function toElectronMenuItems(nodes: TrayMenuNode[]): Electron.MenuItemConstructorOptions[] {
  return nodes.map((node) => {
    if (node.type === "separator") {
      return { type: "separator" };
    }
    const item: Electron.MenuItemConstructorOptions = {
      label: node.label,
      type: node.type === "radio" ? "radio" : "normal",
      enabled: node.enabled,
      checked: node.checked,
      accelerator: node.accelerator,
    };
    if (node.submenu) {
      item.submenu = toElectronMenuItems(node.submenu);
    }
    if (node.action) {
      const action = node.action;
      item.click = () => executeTrayAction(action);
    }
    return item;
  });
}

function updateTrayMenu(): void {
  if (!tray || !serverStore) return;
  const active = getActiveServer();
  const servers = serverStore.list();

  const runningTasksWithConsensus = latestRunningTasks.map((task) => {
    const openConcernsCount = latestConsensusConcernsByTask.get(task.taskId) ?? 0;
    return openConcernsCount > 0 ? { ...task, openConcernsCount } : task;
  });
  let totalOpenConsensusConcerns = 0;
  for (const count of latestConsensusConcernsByTask.values()) {
    totalOpenConsensusConcerns += count;
  }

  const fleetSnap = fleetPulseStore.getSnapshot();
  const isLocalServer = active.kind === "local";
  const installedApps = isLocalServer ? detectInstalledApps() : [];
  const chosenIde = isLocalServer ? pickPreferredIdeApp(installedApps, preferredIdeApp) : null;
  const chosenTerminal = isLocalServer ? pickPreferredTerminalApp(installedApps) : null;

  const presentation = buildTrayPresentation({
    activeServer: {
      id: active.id,
      kind: active.kind,
      name: active.name,
      url: getEffectiveUrl(active),
    },
    servers: servers.map((s) => ({
      id: s.id,
      kind: s.kind,
      name: s.name,
      url: s.url,
    })),
    reachable: latestSummary.reachable,
    version: latestSummary.version,
    error: latestSummary.error,
    runningTasksCount: latestSummary.runningTasks,
    readyTasksCount: latestSummary.readyTasks,
    attentionTasksCount: latestSummary.attentionTasks,
    attentionTotal: latestAttentionTotal,
    waitingUserGates: latestWaitingUserGates,
    waitingUserGatesTotal: latestWaitingUserGatesTotal,
    needsYouWorkItems: latestNeedsYouWorkItems,
    needsYouWorkItemsTotal: latestNeedsYouWorkItemsTotal,
    blockedContractGatesCount: latestBlockedContractGates.size,
    pendingBotMailCount: latestBotCollabSummary?.openMailCount ?? 0,
    pendingBotHandoffsCount: latestBotCollabSummary?.pendingHandoffCount ?? 0,
    circuitBrokenBotMailCount: latestBotCollabSummary?.circuitBrokenCount ?? 0,
    runningTasks: runningTasksWithConsensus,
    activeSessions: fleetSnap.activeSessions,
    activeWorkers: fleetSnap.activeWorkers,
    isLocalServer,
    preferredIdeApp: chosenIde ? { id: chosenIde.id, label: chosenIde.label } : null,
    preferredTerminalApp: chosenTerminal
      ? { id: chosenTerminal.id, label: chosenTerminal.label }
      : null,
    openConsensusConcernsCount: totalOpenConsensusConcerns,
    poolProviders: latestSummary.poolProviders,
    desktopServiceRunning: latestDesktopServiceRunning,
    locale: currentLocale,
    quickAskAccelerator: shortcutManager
      ? shortcutManager.getState().enabled
        ? shortcutManager.getState().quickAskAccelerator
        : null
      : undefined,
    workbenchAccelerator: shortcutManager ? shortcutManager.getState().workbenchAccelerator : undefined,
  });

  if (currentTrayIconVariant !== presentation.iconVariant) {
    currentTrayIconVariant = presentation.iconVariant;
    tray.setImage(createTrayIcon(presentation.iconVariant));
  }
  if (process.platform === "darwin") {
    tray.setTitle(presentation.title);
  }
  tray.setToolTip(presentation.tooltip);
  tray.setContextMenu(Menu.buildFromTemplate(toElectronMenuItems(presentation.items)));
}

function getWindowStateFilePath(): string {
  return path.join(app.getPath("userData"), "window-state.json");
}

function flushMainWindowState(): void {
  if (windowStateSaveTimer) {
    clearTimeout(windowStateSaveTimer);
    windowStateSaveTimer = null;
  }
  if (IS_HEADLESS_MODE || !mainWindow || mainWindow.isDestroyed()) return;
  const isMaximized = mainWindow.isMaximized();
  const bounds = isMaximized && lastNormalMainBounds ? lastNormalMainBounds : mainWindow.getBounds();
  try {
    saveWindowState(getWindowStateFilePath(), {
      x: bounds.x,
      y: bounds.y,
      width: bounds.width,
      height: bounds.height,
      isMaximized,
    });
  } catch {
    // Non-fatal if userData is unwritable
  }
}

function scheduleMainWindowStateSave(): void {
  if (IS_HEADLESS_MODE || !mainWindow || mainWindow.isDestroyed()) return;
  if (!mainWindow.isMaximized() && !mainWindow.isMinimized()) {
    lastNormalMainBounds = mainWindow.getBounds();
  }
  if (windowStateSaveTimer) {
    clearTimeout(windowStateSaveTimer);
  }
  windowStateSaveTimer = setTimeout(() => {
    windowStateSaveTimer = null;
    flushMainWindowState();
  }, WINDOW_STATE_SAVE_DEBOUNCE_MS);
}

function getActiveViewWebContents(): Electron.WebContents | null {
  const focusedBrowser = BrowserWindow.getFocusedWindow();
  if (focusedBrowser && !focusedBrowser.isDestroyed() && !focusedBrowser.webContents.isDestroyed()) {
    return focusedBrowser.webContents;
  }
  if (workspaceView && !workspaceView.webContents.isDestroyed()) {
    return workspaceView.webContents;
  }
  return null;
}

function getTargetWorkbenchWebContents(): Electron.WebContents | null {
  const focused = BrowserWindow.getFocusedWindow();
  if (
    focused &&
    !focused.isDestroyed() &&
    popOutWindows.has(focused) &&
    !focused.webContents.isDestroyed()
  ) {
    return focused.webContents;
  }
  showAndFocusMainWindow();
  if (workspaceView && !workspaceView.webContents.isDestroyed()) {
    return workspaceView.webContents;
  }
  return null;
}

function dispatchWorkspaceCustomEvent(
  wc: Electron.WebContents,
  eventName: string,
  detail?: Record<string, unknown>,
): void {
  if (wc.isDestroyed()) return;
  const script =
    detail === undefined
      ? `window.dispatchEvent(new CustomEvent(${JSON.stringify(eventName)}));`
      : `window.dispatchEvent(new CustomEvent(${JSON.stringify(eventName)}, { detail: ${JSON.stringify(detail)} }));`;
  void wc.executeJavaScript(script).catch(() => {});
}

function openWorkbenchCommandPalette(): void {
  const wc = getTargetWorkbenchWebContents();
  if (!wc) return;
  wc.send("looper-workspace:open-command-palette");
  dispatchWorkspaceCustomEvent(wc, "looper:open-command-palette");
}

function focusWorkbenchPane(input: WorkbenchFocusPaneInput): void {
  const wc = getTargetWorkbenchWebContents();
  if (!wc) return;
  const payload = { pane: input.pane, toggle: Boolean(input.toggle) };
  wc.send("looper-workspace:focus-pane", payload);
  dispatchWorkspaceCustomEvent(wc, "looper:switch-pane", payload);
}

function openWorkbenchDashboard(input: WorkbenchOpenDashboardInput = {}): void {
  showAndFocusMainWindow();
  const routeHash = buildDashboardRouteHash(input);
  navigateMainWindowToHash(routeHash);
  if (!workspaceView || workspaceView.webContents.isDestroyed()) {
    return;
  }
  const wc = workspaceView.webContents;
  const payload = {
    view: input.view ?? null,
    filter: input.filter ?? null,
    projectId: input.projectId ?? null,
    botId: input.botId ?? null,
    search: input.search ?? null,
    toggle: Boolean(input.toggle),
    routeHash,
  };
  const emitOpen = () => {
    if (wc.isDestroyed()) return;
    wc.send("looper-workspace:open-dashboard", payload);
    dispatchWorkspaceCustomEvent(wc, "looper:open-dashboard", payload);
  };
  emitOpen();
  setTimeout(emitOpen, 180);
}

function openWorkbenchTaskDetail(input: WorkbenchOpenTaskDetailInput): void {
  showAndFocusMainWindow();
  const routeHash = buildTaskDetailRouteHash(input);
  navigateMainWindowToHash(routeHash);
  if (!workspaceView || workspaceView.webContents.isDestroyed()) {
    return;
  }
  const wc = workspaceView.webContents;
  const payload = {
    taskId: input.taskId,
    pane: input.pane ?? null,
    inspector: input.inspector ?? null,
    worktreeKey: input.worktreeKey ?? null,
    dispatchId: input.dispatchId ?? null,
    filePath: input.filePath ?? null,
    routeHash,
  };
  const emitOpen = () => {
    if (wc.isDestroyed()) return;
    wc.send("looper-workspace:open-task-detail", payload);
    dispatchWorkspaceCustomEvent(wc, "looper:open-task-detail", payload);
    if (input.pane) {
      dispatchWorkspaceCustomEvent(wc, "looper:switch-pane", {
        pane: input.pane,
        taskId: input.taskId,
      });
    }
  };
  emitOpen();
  setTimeout(emitOpen, 180);
}

async function handleDeepLinkUri(uri: string): Promise<{ ok: boolean; error?: string }> {
  const deepLink = parseLooperDeepLink(uri);
  if (deepLink) {
    if (deepLink.kind === "dashboard") {
      openWorkbenchDashboard({
        view: deepLink.view,
        filter: deepLink.filter,
        projectId: deepLink.projectId,
        botId: deepLink.botId,
        search: deepLink.search,
      });
      return { ok: true };
    }
    openWorkbenchTaskDetail({
      taskId: deepLink.taskId,
      pane: deepLink.pane,
      inspector: deepLink.inspector,
    });
    return { ok: true };
  }
  return handlePairingUri(uri);
}

function jumpToWorkbenchWorktreeDiff(input: WorkbenchJumpToDiffInput): void {
  showAndFocusMainWindow();
  if (input.routeHash) {
    navigateMainWindowToHash(input.routeHash);
  }
  if (!workspaceView || workspaceView.webContents.isDestroyed()) {
    return;
  }
  const wc = workspaceView.webContents;
  const payload = {
    worktreeKey: input.worktreeKey,
    dispatchId: input.dispatchId ?? null,
    filePath: input.filePath ?? null,
    routeHash: input.routeHash ?? null,
  };
  const emitJump = () => {
    if (wc.isDestroyed()) return;
    wc.send("looper-workspace:jump-to-diff", payload);
    dispatchWorkspaceCustomEvent(wc, "looper:jump-to-diff", payload);
    dispatchWorkspaceCustomEvent(wc, "looper:switch-pane", {
      pane: "diff" as WorkbenchPaneId,
      ...payload,
    });
  };
  emitJump();
  if (input.routeHash) {
    // Re-emit shortly after hash navigation in case the target workspace view mounts asynchronously.
    setTimeout(emitJump, 180);
  }
}

function setupApplicationMenu(): void {
  const isMac = process.platform === "darwin";
  const isZh = currentLocale === "zh";
  const shortcutState = shortcutManager?.getState();
  const quickAskMenuAccelerator =
    shortcutState?.enabled && shortcutState.quickAskAccelerator
      ? shortcutState.quickAskAccelerator
      : undefined;
  const template: Electron.MenuItemConstructorOptions[] = [
    ...(isMac
      ? [
          {
            label: app.name || "Looper",
            submenu: [
              { role: "about" as const, ...(isZh ? { label: "关于 Looper" } : {}) },
              { type: "separator" as const },
              { label: tx("检查更新…", "Check for Updates…"), click: () => void handleCheckForUpdates() },
              { type: "separator" as const },
              {
                label: tx("快速提问…", "Quick Ask…"),
                ...(quickAskMenuAccelerator ? { accelerator: quickAskMenuAccelerator } : {}),
                click: () => openQuickAskWindow(),
              },
              {
                label: tx("全局快捷键设置…", "Global Shortcuts…"),
                click: () => openShortcutsPopover(),
              },
              { type: "separator" as const },
              { role: "services" as const, ...(isZh ? { label: "服务" } : {}) },
              { type: "separator" as const },
              { role: "hide" as const, ...(isZh ? { label: "隐藏 Looper" } : {}) },
              { role: "hideOthers" as const, ...(isZh ? { label: "隐藏其他" } : {}) },
              { role: "unhide" as const, ...(isZh ? { label: "全部显示" } : {}) },
              { type: "separator" as const },
              {
                label: tx("退出 Looper", "Quit Looper"),
                accelerator: "CommandOrControl+Q",
                click: () => {
                  isQuitting = true;
                  app.quit();
                },
              },
            ],
          },
        ]
      : []),
    {
      label: tx("编辑", "Edit"),
      submenu: [
        { role: "undo", ...(isZh ? { label: "撤销" } : {}) },
        { role: "redo", ...(isZh ? { label: "重做" } : {}) },
        { type: "separator" },
        { role: "cut", ...(isZh ? { label: "剪切" } : {}) },
        { role: "copy", ...(isZh ? { label: "拷贝" } : {}) },
        { role: "paste", ...(isZh ? { label: "粘贴" } : {}) },
        ...(isMac ? [{ role: "pasteAndMatchStyle" as const, ...(isZh ? { label: "粘贴并匹配样式" } : {}) }] : []),
        { role: "delete", ...(isZh ? { label: "删除" } : {}) },
        { type: "separator" },
        { role: "selectAll", ...(isZh ? { label: "全选" } : {}) },
      ],
    },
    {
      label: tx("视图", "View"),
      submenu: [
        {
          label: tx("重新加载", "Reload"),
          accelerator: "CommandOrControl+R",
          click: () => getActiveViewWebContents()?.reload(),
        },
        {
          label: tx("强制重新加载", "Force Reload"),
          accelerator: "CommandOrControl+Shift+R",
          click: () => getActiveViewWebContents()?.reloadIgnoringCache(),
        },
        {
          label: tx("切换开发者工具", "Toggle Developer Tools"),
          accelerator: isMac ? "Alt+Command+I" : "Ctrl+Shift+I",
          click: () => {
            const wc = getActiveViewWebContents();
            if (wc) {
              if (wc.isDevToolsOpened()) wc.closeDevTools();
              else wc.openDevTools({ mode: "detach" });
            }
          },
        },
        { type: "separator" },
        {
          label: tx("实际大小", "Actual Size"),
          accelerator: "CommandOrControl+0",
          click: () => getActiveViewWebContents()?.setZoomLevel(0),
        },
        {
          label: tx("放大", "Zoom In"),
          accelerator: "CommandOrControl+Plus",
          click: () => {
            const wc = getActiveViewWebContents();
            if (wc) wc.setZoomLevel(Math.min(5, wc.getZoomLevel() + 0.5));
          },
        },
        {
          label: tx("缩小", "Zoom Out"),
          accelerator: "CommandOrControl+-",
          click: () => {
            const wc = getActiveViewWebContents();
            if (wc) wc.setZoomLevel(Math.max(-3, wc.getZoomLevel() - 0.5));
          },
        },
        { type: "separator" },
        {
          label: tx("智能闭环观测", "Intelligence Loop"),
          click: () => navigateMainWindowToHash("#dashboard"),
        },
        {
          label: tx("Mode C 桌面体检", "Mode C Desktop Doctor"),
          click: () => navigateMainWindowToHash("#settings/browser"),
        },
        { type: "separator" },
        {
          label: "语言 / Language",
          submenu: buildLanguageSubmenu(),
        },
        { type: "separator" },
        { role: "togglefullscreen", ...(isZh ? { label: "切换全屏" } : {}) },
      ],
    },
    {
      label: tx("工作台", "Workbench"),
      submenu: [
        ...getWorkbenchMenuShortcuts(process.platform).flatMap(
          (shortcut): Electron.MenuItemConstructorOptions[] => {
            if (shortcut.id === "command_palette") {
              return [
                {
                  label: isZh ? shortcut.labelZh : shortcut.labelEn,
                  accelerator: shortcut.accelerator,
                  click: () => openWorkbenchCommandPalette(),
                },
                { type: "separator" },
              ];
            }
            if (shortcut.id === "toggle_task_board") {
              return [
                {
                  label: isZh ? shortcut.labelZh : shortcut.labelEn,
                  accelerator: shortcut.accelerator,
                  click: () => openWorkbenchDashboard({ view: "board", toggle: true }),
                },
                { type: "separator" },
              ];
            }
            if (shortcut.id === "toggle_diff") {
              return [
                { type: "separator" },
                {
                  label: isZh ? shortcut.labelZh : shortcut.labelEn,
                  accelerator: shortcut.accelerator,
                  click: () => focusWorkbenchPane({ pane: "diff", toggle: true }),
                },
              ];
            }
            if (shortcut.pane) {
              const targetPane = shortcut.pane;
              return [
                {
                  label: isZh ? shortcut.labelZh : shortcut.labelEn,
                  accelerator: shortcut.accelerator,
                  click: () => focusWorkbenchPane({ pane: targetPane }),
                },
              ];
            }
            return [];
          },
        ),
      ],
    },
    {
      label: tx("窗口", "Window"),
      submenu: [
        {
          label: tx("新建独立窗口", "New Pop-out Window"),
          accelerator: "CommandOrControl+Shift+N",
          click: () => {
            if (quickAskWindow && !quickAskWindow.isDestroyed() && quickAskWindow.isFocused()) {
              quickAskWindow.webContents.send("looper-shell:quick-ask-shortcut", {
                action: "reject-gate",
              });
              return;
            }
            void openPopOutWindow();
          },
        },
        {
          label: tx("快速提问", "Quick Ask"),
          ...(quickAskMenuAccelerator ? { accelerator: quickAskMenuAccelerator } : {}),
          click: () => openQuickAskWindow(),
        },
        {
          label: tx("全局快捷键设置…", "Global Shortcuts…"),
          click: () => openShortcutsPopover(),
        },
        { type: "separator" },
        { role: "minimize", ...(isZh ? { label: "最小化" } : {}) },
        ...(isMac ? [{ role: "zoom" as const, ...(isZh ? { label: "缩放" } : {}) }] : []),
        { role: "close", ...(isZh ? { label: "关闭窗口" } : {}) },
        ...(isMac
          ? [
              { type: "separator" as const },
              { role: "front" as const, ...(isZh ? { label: "前置全部窗口" } : {}) },
            ]
          : []),
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function createMainWindow(): void {
  const restored = IS_HEADLESS_MODE
    ? { width: DEFAULT_WINDOW_WIDTH, height: DEFAULT_WINDOW_HEIGHT, isMaximized: false }
    : loadWindowState(
        getWindowStateFilePath(),
        screen.getAllDisplays().map((d) => d.workArea),
      );

  mainWindow = new BaseWindow({
    x: restored.x,
    y: restored.y,
    width: restored.width,
    height: restored.height,
    minWidth: MIN_WINDOW_WIDTH,
    minHeight: MIN_WINDOW_HEIGHT,
    show: !IS_SMOKE_TEST,
    backgroundColor: getShellBgColor(),
    title: "Looper",
    titleBarStyle: process.platform === "darwin" ? "hidden" : "default",
    trafficLightPosition: process.platform === "darwin" ? { x: 14, y: 11 } : undefined,
  });

  lastNormalMainBounds = mainWindow.getBounds();
  if (restored.isMaximized && !IS_HEADLESS_MODE) {
    mainWindow.maximize();
  }

  chromeView = new WebContentsView({
    webPreferences: {
      preload: PRELOAD_SHELL,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  mainWindow.contentView.addChildView(chromeView);
  throttlingManager.register(
    "main-chrome",
    chromeView.webContents,
    Boolean(!IS_SMOKE_TEST && mainWindow.isVisible() && !mainWindow.isMinimized()),
  );

  const signalMainWindowReady = () => {
    if (mainWindowReadyFallbackTimer) {
      clearTimeout(mainWindowReadyFallbackTimer);
      mainWindowReadyFallbackTimer = null;
    }
    startupDeferralQueue?.markReady();
  };
  (mainWindow as unknown as { once?: (event: string, listener: () => void) => void }).once?.(
    "ready-to-show",
    signalMainWindowReady,
  );
  chromeView.webContents.once("did-finish-load", signalMainWindowReady);
  if (!mainWindowReadyFallbackTimer) {
    mainWindowReadyFallbackTimer = setTimeout(signalMainWindowReady, 1500);
  }

  void chromeView.webContents.loadFile(path.join(SHELL_DIR, "shell.html"));

  mainWindow.on("show", () => {
    throttlingManager.setVisible("main-workspace", true);
    throttlingManager.setVisible("main-chrome", true);
  });
  mainWindow.on("restore", () => {
    throttlingManager.setVisible("main-workspace", true);
    throttlingManager.setVisible("main-chrome", true);
  });
  mainWindow.on("hide", () => {
    throttlingManager.setVisible("main-workspace", false);
    throttlingManager.setVisible("main-chrome", false);
  });
  mainWindow.on("minimize", () => {
    throttlingManager.setVisible("main-workspace", false);
    throttlingManager.setVisible("main-chrome", false);
  });
  mainWindow.on("resize", () => {
    layoutViews();
    scheduleMainWindowStateSave();
  });
  mainWindow.on("move", scheduleMainWindowStateSave);
  mainWindow.on("maximize", () => {
    layoutViews();
    scheduleMainWindowStateSave();
  });
  mainWindow.on("unmaximize", () => {
    layoutViews();
    scheduleMainWindowStateSave();
  });
  mainWindow.on("enter-full-screen", layoutViews);
  mainWindow.on("leave-full-screen", layoutViews);
  mainWindow.on("close", (event) => {
    flushMainWindowState();
    if (!isQuitting && !IS_HEADLESS_MODE && process.platform === "darwin") {
      event.preventDefault();
      mainWindow?.hide();
    }
  });
  mainWindow.on("closed", () => {
    embeddedBrowserManager?.dispose();
    embeddedBrowserManager = null;
    throttlingManager.unregister("main-workspace");
    throttlingManager.unregister("main-chrome");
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
      label: `${localizeServerDisplayName(s.name, currentLocale)} — ${s.url}`,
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
          label: tx("移除远程服务器", "Remove Remote Server"),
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
      { label: tx("+ 添加 / 配对远程服务器…", "+ Add / Pair Remote Server…"), click: () => openPairDialog() },
    );
    Menu.buildFromTemplate(items).popup({ window: mainWindow, x, y });
  });

  ipcMain.handle("looper-shell:open-service-menu", (_event, x: number, y: number) => {
    if (!mainWindow) return;
    const engSnap = standaloneEngine?.getSnapshot();
    const isStandaloneActive = Boolean(engSnap?.available && engSnap.mode === "standalone");
    const menuItems: Electron.MenuItemConstructorOptions[] = [];

    if (isStandaloneActive && engSnap) {
      menuItems.push(
        {
          label: tx(
            `内嵌引擎: v${engSnap.bundle?.looperVersion ?? "?"} (PG :${engSnap.pgPort} · HTTP :${engSnap.httpPort})`,
            `Embedded Engine: v${engSnap.bundle?.looperVersion ?? "?"} (PG :${engSnap.pgPort} · HTTP :${engSnap.httpPort})`,
          ),
          enabled: false,
        },
        {
          label: tx("重启内嵌 Looper 引擎", "Restart Embedded Engine"),
          click: () => void restartStandaloneAndAttach(),
        },
        {
          label: tx("停止内嵌 Looper 引擎", "Stop Embedded Engine"),
          click: () => void standaloneEngine?.stopEngine().then(() => showOfflineStatusPage()),
        },
        {
          label: tx("开机自启后台引擎", "Start Engine at Login"),
          type: "checkbox",
          checked: engSnap.runAtLoad,
          click: (item) => void standaloneEngine?.setRunAtLoad(item.checked),
        },
        {
          label: tx("退出桌面应用时…", "When Quitting Desktop App…"),
          submenu: [
            {
              label: tx("每次询问", "Ask Every Time"),
              type: "radio",
              checked: engSnap.quitPolicy === "ask",
              click: () => standaloneEngine?.setQuitPolicy("ask"),
            },
            {
              label: tx("保持后台引擎继续运行", "Keep Engine Running in Background"),
              type: "radio",
              checked: engSnap.quitPolicy === "keep_running",
              click: () => standaloneEngine?.setQuitPolicy("keep_running"),
            },
            {
              label: tx("停止后台引擎并退出", "Stop Engine on Quit"),
              type: "radio",
              checked: engSnap.quitPolicy === "stop_engine",
              click: () => standaloneEngine?.setQuitPolicy("stop_engine"),
            },
          ],
        },
        { type: "separator" },
        {
          label: tx("安装命令行工具 (looper / loopercli)…", "Install CLI Tools (looper / loopercli)…"),
          click: () => void handleInstallStandaloneCliInteractive(),
        },
        {
          label: tx("导出脱敏诊断包…", "Export Sanitized Diagnostics…"),
          click: () => void handleExportStandaloneDiagnosticsInteractive(),
        },
        {
          label: tx("打开 Standalone 数据目录", "Open Standalone Data Folder"),
          click: () => void shell.openPath(engSnap.appSupportRoot),
        },
        {
          label: tx("切换为接入外部 ~/.looper 服务", "Switch to External ~/.looper Service"),
          click: () => void handleStandaloneModeChoice("external_local"),
        },
      );
    } else {
      menuItems.push(
        {
          label: tx("启动本地 Looper 服务", "Start Local Looper Service"),
          click: () => void runLooperServiceAction("start").then(() => attachActiveServer()),
        },
        {
          label: tx("重启本地 Looper 服务", "Restart Local Looper Service"),
          click: () => void runLooperServiceAction("restart").then(() => attachActiveServer()),
        },
      );
      if (engSnap?.available) {
        menuItems.push({
          label: tx("切换为内嵌 Standalone 引擎", "Switch to Embedded Standalone Engine"),
          click: () => void handleStandaloneModeChoice("standalone"),
        });
      }
    }

    menuItems.push(
      {
        label: tx("打开 serve.log", "Open serve.log"),
        click: () => void shell.openPath(resolveServeLogPath(getActiveLocalRuntimeRoot())),
      },
      { type: "separator" },
      { label: tx("立即刷新状态", "Refresh Status Now"), click: () => void pollSummaryNow() },
      { label: tx("重新认证本地会话", "Re-authenticate Local Session"), click: () => void attachActiveServer() },
      { type: "separator" },
      { label: tx("全局快捷键设置…", "Global Shortcuts…"), click: () => openShortcutsPopover() },
      {
        label: "语言 / Language",
        submenu: buildLanguageSubmenu(),
      },
    );

    const menu = Menu.buildFromTemplate(menuItems);
    menu.popup({ window: mainWindow, x, y });
  });

  ipcMain.handle("looper-shell:open-pair-dialog", () => openPairDialog());
  ipcMain.handle("looper-shell:close-pair-dialog", () => {
    if (pairWindow && !pairWindow.isDestroyed()) pairWindow.close();
  });
  ipcMain.handle("looper-shell:open-quick-ask", () => openQuickAskWindow());
  ipcMain.handle("looper-shell:close-quick-ask", () => {
    quickAskOpenSeq += 1;
    pendingQuickAskFrontmostApp = null;
    if (quickAskWindow && !quickAskWindow.isDestroyed()) quickAskWindow.hide();
  });
  ipcMain.handle("looper-shell:snap-context", async (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:snap-context");
    }
    return captureContextSnap({
      readFrontmostApp: async () => {
        if (pendingQuickAskFrontmostApp?.appName) {
          return pendingQuickAskFrontmostApp;
        }
        if (IS_HEADLESS_MODE) {
          return { appName: null, windowTitle: null };
        }
        const fresh = await readMacFrontmostApp();
        if (fresh.appName) {
          pendingQuickAskFrontmostApp = fresh;
        }
        return fresh;
      },
      readClipboardText: async () => {
        try {
          return await clipboard.readText();
        } catch {
          return null;
        }
      },
      readClipboardImage: async () => {
        try {
          const items = await clipboard.read();
          for (const item of items) {
            const imageMime = item.types.find((t) => t.toLowerCase().startsWith("image/"));
            if (!imageMime) continue;
            const payload = await item.getType(imageMime);
            if (payload && typeof (payload as Blob).arrayBuffer === "function") {
              const buf = Buffer.from(await (payload as Blob).arrayBuffer());
              const img = nativeImage.createFromBuffer(buf);
              if (!img || img.isEmpty()) continue;
              const size = img.getSize();
              if (size.width > 0 && size.height > 0) {
                const rawSubtype =
                  imageMime.split("/")[1]?.split(";")[0]?.trim().toUpperCase() || "PNG";
                const format = rawSubtype === "JPEG" ? "JPG" : rawSubtype;
                return { width: size.width, height: size.height, format };
              }
            }
          }
          return null;
        } catch {
          return null;
        }
      },
    });
  });
  ipcMain.handle(
    "looper-shell:format-context-snap",
    (
      event,
      input: {
        snap: ContextSnapPayload | null;
        selection: ContextSnapSelection;
        locale?: DesktopLocale;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:format-context-snap");
      }
      const locale =
        input?.locale === "zh" || input?.locale === "en" ? input.locale : currentLocale;
      return formatContextSnapBlock(input?.snap, input?.selection, locale);
    },
  );
  ipcMain.handle("shortcuts:get", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for shortcuts:get");
    }
    return shortcutManager!.getState();
  });
  ipcMain.handle("shortcuts:set", (event, input: ShortcutSetInput) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for shortcuts:set");
    }
    const payload = input && typeof input === "object" ? input : {};
    return shortcutManager!.setQuickAskShortcut(payload);
  });
  ipcMain.handle("shortcuts:reset", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for shortcuts:reset");
    }
    return shortcutManager!.resetQuickAskShortcut();
  });
  ipcMain.handle("shortcuts:open-popover", (event, anchor?: { x: number; y: number }) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for shortcuts:open-popover");
    }
    openShortcutsPopover(anchor);
  });
  ipcMain.handle("shortcuts:close-popover", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for shortcuts:close-popover");
    }
    closeShortcutsPopover();
  });
  ipcMain.handle("looper-shell:open-main-route", (_event, hash?: string) => {
    navigateMainWindowToHash(hash);
  });
  const intelligenceHealthCache = createIntelligenceHealthCache(15_000);
  ipcMain.handle("looper-shell:get-fleet-pulse", () => fleetPulseStore.getSnapshot());
  ipcMain.handle("looper-shell:intelligence-health", async (event, forceRefresh?: boolean) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:intelligence-health");
    }
    const active = getActiveServer();
    return intelligenceHealthCache.get(
      active.id,
      async () => {
        const auth = await getActiveServerAuthParams();
        return fetchIntelligenceHealthSummary(auth, {
          days: 7,
          timeoutMs: 3_500,
          isLocalServer: active.kind === "local",
          localDoctorFn: () => desktopServiceManager.doctor(),
        });
      },
      Boolean(forceRefresh),
    );
  });
  ipcMain.handle("looper-shell:open-system-settings", async (event, pane: unknown) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:open-system-settings");
    }
    const active = getActiveServer();
    if (active.kind !== "local") {
      return { ok: false, error: "Desktop service is only available on the Local Looper server" };
    }
    if (typeof pane !== "string") {
      return { ok: false, error: "unsupported_settings_pane" };
    }
    const targetUrl = resolveSystemSettingsUrl(pane);
    if (!targetUrl) {
      return { ok: false, error: "unsupported_settings_pane" };
    }
    try {
      await shell.openExternal(targetUrl);
      return { ok: true };
    } catch (err) {
      return {
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      };
    }
  });
  ipcMain.handle(
    "looper-shell:open-workspace-hash",
    async (
      event,
      hash: string,
      options?: { popout?: boolean; title?: string },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:open-workspace-hash");
      }
      const routeHash = typeof hash === "string" && hash.trim() ? hash.trim() : "#work";
      if (options?.popout) {
        return openRegisteredPopoutWindow({
          key: derivePopoutKeyFromHash(routeHash),
          routeHash,
          title: typeof options.title === "string" ? options.title : undefined,
        });
      }
      navigateMainWindowToHash(routeHash);
      return { ok: true };
    },
  );
  ipcMain.handle("looper-shell:create-workspace-session", async (event, botId?: string) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:create-workspace-session");
    }
    const auth = await getActiveServerAuthParams();
    const res = await createWorkspaceSessionRoute({ ...auth, botId });
    navigateMainWindowToHash(res.hash);
    scheduleFleetPulseResync();
    return res;
  });
  ipcMain.handle("looper-shell:open-fleet-popover", (event, anchor?: { x: number; y: number }) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:open-fleet-popover");
    }
    openFleetPopover(anchor);
  });
  ipcMain.handle("looper-shell:close-fleet-popover", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:close-fleet-popover");
    }
    closeFleetPopover();
  });
  ipcMain.handle(
    "looper-shell:open-fleet-item-menu",
    (
      event,
      input: {
        x: number;
        y: number;
        routeHash: string;
        title: string;
        dirPath?: string | null;
        terminalKey?: string | null;
      },
    ) => {
      if (!isTrustedShellSender(event.sender) || !mainWindow) return;
      const routeHash =
        typeof input?.routeHash === "string" && input.routeHash.trim()
          ? input.routeHash.trim()
          : "#work";
      const title =
        typeof input?.title === "string" && input.title.trim() ? input.title.trim() : "Looper";
      const dirPath =
        typeof input?.dirPath === "string" && input.dirPath.trim() ? input.dirPath.trim() : null;
      const isLocal = getActiveServer().kind === "local";
      const installed = isLocal ? detectInstalledApps() : [];
      const ideApp = isLocal ? pickPreferredIdeApp(installed, preferredIdeApp) : null;
      const termApp = isLocal ? pickPreferredTerminalApp(installed) : null;

      const items: Electron.MenuItemConstructorOptions[] = [
        {
          label: tx("在当前窗口打开", "Open in Active Window"),
          click: () => navigateMainWindowToHash(routeHash),
        },
        {
          label: tx("在独立窗口打开", "Open in Popout Window"),
          click: () => {
            void openRegisteredPopoutWindow({
              key: derivePopoutKeyFromHash(routeHash),
              routeHash,
              title,
            });
          },
        },
      ];
      if (isLocal && dirPath) {
        items.push(
          { type: "separator" },
          {
            label: tx(
              `在 ${ideApp?.label || "IDE"} 中打开目录`,
              `Open Folder in ${ideApp?.label || "IDE"}`,
            ),
            click: () => void openWorktreeIdeForLocalServer(dirPath, ideApp?.id),
          },
          {
            label: tx(
              `在 ${termApp?.label || "终端"} 中打开终端`,
              `Open Terminal (${termApp?.label || "Terminal"})`,
            ),
            click: () =>
              void openWorktreeTerminalForLocalServer({
                dirPath,
                appId: termApp?.id,
                key: input.terminalKey || undefined,
                routeHash,
              }),
          },
        );
      }
      Menu.buildFromTemplate(items).popup({
        window: mainWindow,
        x: Math.round(input.x),
        y: Math.round(input.y),
      });
    },
  );
  ipcMain.handle("looper-shell:list-worktree-apps", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:list-worktree-apps");
    }
    const isLocal = getActiveServer().kind === "local";
    const apps = isLocal ? detectInstalledApps() : [];
    const chosenIde = isLocal ? pickPreferredIdeApp(apps, preferredIdeApp) : null;
    const chosenTerm = isLocal ? pickPreferredTerminalApp(apps) : null;
    return {
      isLocal,
      apps: apps.map(({ id, label }) => ({ id, label })),
      preferredIdeApp: chosenIde?.id ?? null,
      preferredTerminalApp: chosenTerm?.id ?? null,
    };
  });
  ipcMain.handle("looper-shell:set-preferred-ide-app", (event, appId: WorktreeAppId) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:set-preferred-ide-app");
    }
    if (!isWorktreeAppId(appId)) {
      return { ok: false, preferredIdeApp: preferredIdeApp ?? null };
    }
    preferredIdeApp = appId;
    if (!IS_HEADLESS_MODE) {
      saveAppearanceSafely(getAppearanceFilePath());
    }
    broadcastShellState();
    return { ok: true, preferredIdeApp };
  });
  ipcMain.handle(
    "looper-shell:open-worktree-ide",
    async (event, dirPath: string, appId?: WorktreeAppId) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:open-worktree-ide");
      }
      return openWorktreeIdeForLocalServer(dirPath, appId);
    },
  );
  ipcMain.handle(
    "looper-shell:open-worktree-terminal",
    async (
      event,
      input: {
        dirPath: string;
        appId?: WorktreeAppId;
        key?: string;
        mode?: "external" | "builtin";
        routeHash?: string;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:open-worktree-terminal");
      }
      return openWorktreeTerminalForLocalServer(input);
    },
  );
  ipcMain.handle("looper-shell:open-fleet-menu", (event, x: number, y: number) => {
    if (!isTrustedShellSender(event.sender) || !mainWindow) return;
    const snap = fleetPulseStore.getSnapshot();
    const nowMs = Date.now();
    const isLocal = getActiveServer().kind === "local";
    const installed = isLocal ? detectInstalledApps() : [];
    const ideApp = isLocal ? pickPreferredIdeApp(installed, preferredIdeApp) : null;
    const termApp = isLocal ? pickPreferredTerminalApp(installed) : null;
    const items: Electron.MenuItemConstructorOptions[] = [];

    if (!snap.reachable) {
      items.push({ label: tx("服务器离线", "Server offline"), enabled: false });
    } else {
      const workingCount = snap.activeWorkers.filter(
        (w) => w.state === "working" || w.state === "starting",
      ).length;
      const groups = buildFleetSessionTree(snap);
      items.push({
        label: tx(
          `Bot 会话与 Worker (${snap.activeSessions.length} 会话 · ${workingCount}/${snap.activeWorkers.length} 活跃)`,
          `Bot Sessions & Workers (${snap.activeSessions.length} sessions · ${workingCount}/${snap.activeWorkers.length} live)`,
        ),
        enabled: false,
      });

      if (groups.length > 0) {
        items.push({ type: "separator" });
        for (const group of groups.slice(0, 10)) {
          const botLabel = formatBotDisplayName(group.botId, group.botName, currentLocale);
          const icon =
            group.runtimeState === "needs_you"
              ? "▲"
              : group.runtimeState === "working"
                ? "●"
                : "○";
          const projSuffix = group.projectName ? ` [${group.projectName}]` : "";
          const workerSuffix =
            group.totalWorkers > 0 ? ` · ⚡${group.workingWorkers}/${group.totalWorkers}` : "";
          const groupTitle = `${icon} ${botLabel} · ${group.title}${projSuffix}${workerSuffix}`;
          const submenu: Electron.MenuItemConstructorOptions[] = [
            {
              label: tx("打开会话", "Open Session"),
              click: () => navigateMainWindowToHash(group.routeHash),
            },
            {
              label: tx("独立窗口", "Popout Window"),
              click: () => {
                void openRegisteredPopoutWindow({
                  key: derivePopoutKeyFromHash(group.routeHash),
                  routeHash: group.routeHash,
                  title: `${botLabel} · ${group.title}`,
                });
              },
            },
          ];
          if (isLocal && group.resolvedWorkDir) {
            const dir = group.resolvedWorkDir;
            submenu.push(
              { type: "separator" },
              {
                label: tx(`在 ${ideApp?.label || "IDE"} 中打开`, `Open in ${ideApp?.label || "IDE"}`),
                click: () => void openWorktreeIdeForLocalServer(dir, ideApp?.id),
              },
              {
                label: tx(
                  `在 ${termApp?.label || "终端"} 中打开终端`,
                  `Open Terminal (${termApp?.label || "Terminal"})`,
                ),
                click: () =>
                  void openWorktreeTerminalForLocalServer({
                    dirPath: dir,
                    appId: termApp?.id,
                    key: `session:${group.groupKey}`,
                    routeHash: group.routeHash,
                  }),
              },
            );
          }
          const flatWorkers = flattenWorkerTree(group.workers).slice(0, 8);
          if (flatWorkers.length > 0) {
            submenu.push({ type: "separator" });
            for (const { node, depth } of flatWorkers) {
              const worker = node.worker;
              const hash = buildWorkerRouteHash(worker);
              const isWorking = worker.state === "working" || worker.state === "starting";
              const elapsed = isWorking
                ? formatFleetElapsed(worker.currentActivityStartedAt, nowMs)
                : "";
              const act =
                worker.currentActivity ||
                (isWorking ? tx("执行中", "working") : tx("待命", "idle"));
              const seatLabel = formatWorkerSeatLabel(worker.seatKey);
              const indent = depth > 1 ? `${"  ".repeat(Math.min(3, depth - 1))}└─ ` : "↳ ";
              const workerLine = `${indent}${seatLabel}: ${act}${elapsed ? ` (${elapsed})` : ""}`;
              const workerSub: Electron.MenuItemConstructorOptions[] = [
                {
                  label: tx("打开 Worker 对话", "Open Worker"),
                  click: () => navigateMainWindowToHash(hash),
                },
                {
                  label: tx("独立窗口", "Popout Window"),
                  click: () => {
                    void openRegisteredPopoutWindow({
                      key: derivePopoutKeyFromHash(hash),
                      routeHash: hash,
                      title: `${botLabel} › ${seatLabel}`,
                    });
                  },
                },
              ];
              if (isLocal && node.resolvedWorkDir) {
                const wdir = node.resolvedWorkDir;
                workerSub.push(
                  { type: "separator" },
                  {
                    label: tx(
                      `在 ${ideApp?.label || "IDE"} 中打开`,
                      `Open in ${ideApp?.label || "IDE"}`,
                    ),
                    click: () => void openWorktreeIdeForLocalServer(wdir, ideApp?.id),
                  },
                  {
                    label: tx(
                      `在 ${termApp?.label || "终端"} 中打开终端`,
                      `Open Terminal (${termApp?.label || "Terminal"})`,
                    ),
                    click: () =>
                      void openWorktreeTerminalForLocalServer({
                        dirPath: wdir,
                        appId: termApp?.id,
                        key: `worker:${worker.dispatchId}`,
                        routeHash: hash,
                      }),
                  },
                );
              }
              submenu.push({
                label: workerLine.length > 72 ? `${workerLine.slice(0, 71)}…` : workerLine,
                submenu: workerSub,
              });
            }
          }
          items.push({
            label: groupTitle.length > 72 ? `${groupTitle.slice(0, 71)}…` : groupTitle,
            submenu,
          });
        }
      }

      items.push(
        { type: "separator" },
        {
          label: tx("+ 新建工作区会话", "+ New Workspace Session"),
          click: () => {
            void (async () => {
              const auth = await getActiveServerAuthParams();
              const res = await createWorkspaceSessionRoute(auth);
              navigateMainWindowToHash(res.hash);
              scheduleFleetPulseResync();
            })();
          },
        },
      );
    }

    Menu.buildFromTemplate(items).popup({
      window: mainWindow,
      x: Math.round(x),
      y: Math.round(y),
    });
  });
  ipcMain.handle("looper-shell:quick-ask-resize", (_event, height: number) => {
    if (typeof height === "number" && Number.isFinite(height)) {
      resizeQuickAskWindow(height);
    }
  });
  ipcMain.handle("looper-shell:quick-ask-targets", async () => {
    const newSessionItem: QuickAskIpcTargetItem = {
      kind: "new-session",
      id: "new-session",
      managerId: "manager",
      name: tx("+ 新建会话", "+ New Session"),
      canSend: true,
    };
    const defaultManagerItem: QuickAskIpcTargetItem = {
      kind: "manager",
      id: "manager",
      name: tx("秘书", "Secretary"),
      canSend: true,
    };
    try {
      const auth = await getActiveServerAuthParams();
      const baseTargets = await fetchOperatorChatTargets(auth).catch(() => []);
      const managers = baseTargets
        .filter((t) => t.kind === "manager")
        .map((m) => ({
          ...m,
          name: formatBotDisplayName(m.id, m.name, currentLocale),
        }));
      const planners = baseTargets.filter((t) => t.kind === "planner");
      const effectiveManagers: QuickAskIpcTargetItem[] =
        managers.length > 0 ? managers : [defaultManagerItem];
      const [sessionTargets, specialistsRes] = await Promise.all([
        fetchQuickAskSessionTargets(
          auth,
          24,
          effectiveManagers.map((m) => m.id),
        ).catch(() => []),
        fetchResidentSpecialists({ ...auth, scope: "all", status: "active" }).catch(() => ({
          supported: false,
          specialists: [],
        })),
      ]);
      const specialistItems: QuickAskIpcTargetItem[] = specialistsRes.specialists
        .filter((s) => s.directChatEnabled && s.status === "active")
        .map((s) => ({
          kind: "specialist",
          id: s.id,
          specialistId: s.id,
          projectId: s.projectId,
          scope: s.scope,
          roleKind: s.roleKind,
          charter: s.charter,
          memoryVersion: s.memoryVersion,
          activeDispatchCount: s.activeDispatchCount,
          activeDirectChatDispatchId: s.activeDirectChatDispatchId,
          activeDirectChatSessionId: s.activeDirectChatSessionId,
          sessionId: s.activeDirectChatSessionId ?? undefined,
          name: s.displayName,
          canSend: true,
        }));
      const newSessionItems: QuickAskIpcTargetItem[] = effectiveManagers.map((m) =>
        m.id === "manager"
          ? newSessionItem
          : {
              kind: "new-session",
              id: m.id,
              managerId: m.id,
              name: tx(`+ 新建 ${m.name} 会话`, `+ New ${m.name} Session`),
              canSend: true,
            },
      );
      const combined: QuickAskIpcTargetItem[] = [
        ...effectiveManagers,
        ...newSessionItems,
        ...specialistItems,
        ...sessionTargets,
        ...planners,
      ];
      return { ok: true, targets: combined };
    } catch (err) {
      return {
        ok: false,
        targets: [defaultManagerItem, newSessionItem],
        error: err instanceof Error ? err.message : String(err),
      };
    }
  });
  ipcMain.handle(
    "looper-shell:quick-ask-create-session",
    async (
      event,
      input: { name?: string; managerId?: string; profileId?: string | null },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-create-session");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const managerId = input?.managerId?.trim() || "manager";
        const baseName = input?.name?.trim() || "";
        const resolvedName = buildQuickAskSessionName(baseName, currentLocale, !baseName);
        const session = await createQuickAskManagerSession({
          ...auth,
          name: resolvedName,
          managerId,
          profileId: input?.profileId ?? null,
        });
        scheduleFleetPulseResync();
        return { ok: true, session };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:quick-ask-route-events",
    async (
      event,
      input: { botId?: string; sessionKey?: string; limit?: number },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-route-events");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await fetchSessionRoutingEvents({
          ...auth,
          botId: input?.botId,
          sessionKey: input?.sessionKey,
          limit: input?.limit ?? 10,
        });
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: false,
          events: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:quick-ask-reassign-bot",
    async (
      event,
      input: {
        fromBotId: string;
        sessionKey: string;
        toBotId: string;
        handoffSummary?: string;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-reassign-bot");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const result = await reassignSessionBot({
          ...auth,
          fromBotId: input.fromBotId,
          sessionKey: input.sessionKey,
          toBotId: input.toBotId,
          handoffSummary: input.handoffSummary,
        });
        scheduleFleetPulseResync();
        return { ok: true, result };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:quick-ask-reroute",
    async (
      event,
      input: {
        eventId: string;
        toBotId: string;
        targetSessionKey?: string;
        projectId?: string | null;
        handoffSummary?: string;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-reroute");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const result = await rerouteSessionEvent({
          ...auth,
          eventId: input.eventId,
          toBotId: input.toBotId,
          targetSessionKey: input.targetSessionKey,
          projectId: input.projectId,
          handoffSummary: input.handoffSummary,
        });
        scheduleFleetPulseResync();
        return { ok: true, result };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );
  ipcMain.handle("looper-shell:quick-ask-messages", async (_event, target: QuickAskIpcTargetRef) => {
    try {
      if (target?.kind === "new-session") {
        return { ok: true, sessionId: null, messages: [] };
      }
      const auth = await getActiveServerAuthParams();
      if (target?.kind === "session" && target.sessionId) {
        const messages = await fetchMessagesForSessionId(auth, target.sessionId, target.id, 3);
        return { ok: true, sessionId: target.sessionId, messages };
      }
      if (target?.kind === "specialist") {
        if (target.sessionId) {
          const messages = await fetchMessagesForSessionId(auth, target.sessionId, undefined, 3);
          return { ok: true, sessionId: target.sessionId, messages };
        }
        return { ok: true, sessionId: null, messages: [] };
      }
      if (target?.kind === "live_worker" && target.dispatchId) {
        const workerSession = `worker-chat:${target.dispatchId}`;
        const messages = await fetchMessagesForSessionId(auth, workerSession, undefined, 3);
        return { ok: true, sessionId: workerSession, messages };
      }
      const normalizedTarget: QuickAskTargetRef =
        target?.kind === "planner" || target?.kind === "task"
          ? { kind: target.kind, taskId: target.taskId }
          : { kind: "manager", id: target?.id };
      const result = await fetchTargetRecentMessages({ ...auth, target: normalizedTarget, limit: 3 });
      return { ok: true, sessionId: result.sessionId, messages: result.messages };
    } catch (err) {
      return {
        ok: false,
        sessionId: null,
        messages: [],
        error: err instanceof Error ? err.message : String(err),
      };
    }
  });
  ipcMain.handle("looper-shell:quick-ask-gates", async () => {
    try {
      const auth = await getActiveServerAuthParams();
      const result = await fetchWaitingUserGates({ ...auth, limit: 10 });
      latestWaitingUserGates = result.gates;
      latestWaitingUserGatesTotal = result.total;
      updateTrayMenu();
      return { ok: true, gates: result.gates, total: result.total };
    } catch (err) {
      return {
        ok: false,
        gates: latestWaitingUserGates,
        total: latestWaitingUserGatesTotal,
        error: err instanceof Error ? err.message : String(err),
      };
    }
  });
  ipcMain.handle(
    "looper-shell:quick-ask-gate-reply",
    async (
      _event,
      input: {
        taskId: string;
        step: string;
        text: string;
        agendaItemId?: string | null;
        option?: string | null;
      },
    ) => {
      try {
        const auth = await getActiveServerAuthParams();
        await replyToGate({
          ...auth,
          taskId: input.taskId,
          step: input.step,
          text: input.text,
          agendaItemId: input.agendaItemId,
          option: input.option,
        });
        void pollSummaryNow();
        return { ok: true };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:work-items-list",
    async (
      event,
      input?: {
        status?: WorkItemStatus[];
        managerId?: string | null;
        projectId?: string | null;
        needsYouOnly?: boolean;
        limit?: number;
        cursor?: string | null;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:work-items-list");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await listWorkItems({ ...auth, ...(input ?? {}) });
        if (input?.needsYouOnly && res.supported) {
          latestNeedsYouWorkItems = res.items;
          latestNeedsYouWorkItemsTotal = res.total;
          broadcastShellState();
        }
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: true,
          items: [] as WorkItem[],
          total: 0,
          nextCursor: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:work-items-get",
    async (
      event,
      input: { itemId: string; includeEvents?: boolean; includeLinks?: boolean },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:work-items-get");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await getWorkItem({ ...auth, ...input });
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: true,
          item: null,
          events: [],
          links: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:work-items-answer",
    async (
      event,
      input: {
        itemId: string;
        answers: WorkItemAnswerInput[];
        expectedVersion?: number | null;
        nextStatus?: "in_progress" | "done" | "cancelled";
        via?: WorkItemVia;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:work-items-answer");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await answerWorkItem({
          ...auth,
          ...input,
          via: input.via ?? "desktop",
        });
        void pollSummaryNow();
        return { ok: true, ...res };
      } catch (err) {
        if (err instanceof WorkItemConflictError) {
          void pollSummaryNow();
          return {
            ok: false,
            supported: true,
            item: null,
            event: null,
            woke: false,
            conflict: true,
            currentVersion: err.currentVersion,
            currentStatus: err.currentStatus,
            error: err.message,
          };
        }
        return {
          ok: false,
          supported: true,
          item: null,
          event: null,
          woke: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:work-items-set-status",
    async (
      event,
      input: {
        itemId: string;
        status: WorkItemStatus;
        expectedVersion?: number | null;
        wakeSourceKind?: WorkItemWakeSourceKind | null;
        wakeSourceId?: string | null;
        wakeAt?: string | null;
        wakeReason?: string;
        note?: string;
        reopen?: boolean;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:work-items-set-status");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await setWorkItemStatus({ ...auth, ...input });
        void pollSummaryNow();
        return { ok: true, ...res };
      } catch (err) {
        if (err instanceof WorkItemConflictError) {
          void pollSummaryNow();
          return {
            ok: false,
            supported: true,
            item: null,
            event: null,
            conflict: true,
            currentVersion: err.currentVersion,
            currentStatus: err.currentStatus,
            error: err.message,
          };
        }
        return {
          ok: false,
          supported: true,
          item: null,
          event: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:work-items-done",
    async (
      event,
      input: { itemId: string; expectedVersion?: number | null; resolution?: string },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:work-items-done");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await doneWorkItem({ ...auth, ...input });
        void pollSummaryNow();
        return { ok: true, ...res };
      } catch (err) {
        if (err instanceof WorkItemConflictError) {
          void pollSummaryNow();
          return {
            ok: false,
            supported: true,
            item: null,
            event: null,
            conflict: true,
            currentVersion: err.currentVersion,
            currentStatus: err.currentStatus,
            error: err.message,
          };
        }
        return {
          ok: false,
          supported: true,
          item: null,
          event: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:work-items-cancel",
    async (
      event,
      input: { itemId: string; expectedVersion?: number | null; reason?: string },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:work-items-cancel");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await cancelWorkItem({ ...auth, ...input });
        void pollSummaryNow();
        return { ok: true, ...res };
      } catch (err) {
        if (err instanceof WorkItemConflictError) {
          void pollSummaryNow();
          return {
            ok: false,
            supported: true,
            item: null,
            event: null,
            conflict: true,
            currentVersion: err.currentVersion,
            currentStatus: err.currentStatus,
            error: err.message,
          };
        }
        return {
          ok: false,
          supported: true,
          item: null,
          event: null,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:automations-list",
    async (
      event,
      input?: {
        kind?: AutomationKind;
        enabled?: boolean;
        managerId?: string;
        projectId?: string;
        limit?: number;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:automations-list");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await listAutomations({ ...auth, ...(input ?? {}) });
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: true,
          automations: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:automations-get",
    async (event, input: { automationId: string }) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:automations-get");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await getAutomation({ ...auth, automationId: input.automationId });
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: true,
          automation: null,
          runs: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:automations-watch-pr",
    async (
      event,
      input: {
        entityRef: string;
        managerId?: string;
        projectId?: string | null;
        name?: string;
        originDispatchId?: string | null;
        taskId?: string | null;
        targetSessionKey?: string | null;
        workItemId?: string | null;
        maxFixAttempts?: number;
        whoCanAsk?: string[];
        ownerGate?: boolean;
        prAuthor?: string | null;
        botAllowlist?: string[];
        precheckCommand?: string | null;
        precheckTimeoutSec?: number;
        precheckWorkDir?: string;
      },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:automations-watch-pr");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await registerWatchPrAutomation({ ...auth, ...input });
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: true,
          automation: null,
          watch: null,
          created: false,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:contract-gates-summary",
    async (event, input?: { repo?: string; limit?: number }) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:contract-gates-summary");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const res = await fetchContractGatesSummary({ ...auth, ...(input ?? {}) });
        return { ok: true, ...res };
      } catch (err) {
        return {
          ok: false,
          supported: true,
          policy: null,
          activePreapprovals: [],
          recentDecisions: [],
          blockedDecisionsCount: 0,
          demotedDecisionsCount: 0,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );
  ipcMain.handle(
    "looper-shell:quick-ask-create-task",
    async (
      _event,
      input: { requirement: string; projectId?: string | null; openMainAfter?: boolean },
    ) => {
      try {
        const auth = await getActiveServerAuthParams();
        const created = await createDirectTask({
          ...auth,
          requirement: input.requirement,
          projectId: input.projectId,
        });
        void pollSummaryNow();
        if (input.openMainAfter !== false) {
          navigateMainWindowToHash(`#tasks/${encodeURIComponent(created.taskId)}`);
        }
        return { ok: true, taskId: created.taskId, projectId: created.projectId };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );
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
    await shell.openPath(resolveServeLogPath(getActiveLocalRuntimeRoot()));
  });
  ipcMain.handle("looper-standalone:get-state", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-standalone:get-state");
    }
    return standaloneEngine?.getSnapshot() ?? null;
  });
  ipcMain.handle("looper-standalone:choose-mode", async (event, mode: EngineMode) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-standalone:choose-mode");
    }
    return handleStandaloneModeChoice(mode);
  });
  ipcMain.handle("looper-standalone:restart", async (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-standalone:restart");
    }
    return restartStandaloneAndAttach();
  });
  ipcMain.handle("looper-standalone:stop", async (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-standalone:stop");
    }
    if (!standaloneEngine) return { ok: false, error: "Standalone engine not initialized" };
    try {
      await standaloneEngine.stopEngine();
      await showOfflineStatusPage();
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err instanceof Error ? err.message : String(err) };
    }
  });
  ipcMain.handle("looper-standalone:export-diagnostics", async (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-standalone:export-diagnostics");
    }
    return handleExportStandaloneDiagnosticsInteractive();
  });
  ipcMain.handle("looper-standalone:install-cli", async (event, force: boolean) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-standalone:install-cli");
    }
    if (!standaloneEngine) {
      return { ok: false, installedPaths: [], conflicts: [], error: "Standalone engine unavailable" };
    }
    return standaloneEngine.installCliSymlinks({ force: Boolean(force) });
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
    async (
      _event,
      input:
        | string
        | {
            text: string;
            target?: QuickAskIpcTargetRef;
            sessionId?: string | null;
            delivery?: "steer" | "queue";
            attachments?: QuickAskAttachmentPayload[];
            openMainAfter?: boolean;
          },
      legacyOpenMainAfter?: boolean,
    ) => {
      try {
        const req =
          typeof input === "string"
            ? { text: input, openMainAfter: Boolean(legacyOpenMainAfter) }
            : input;
        const auth = await getActiveServerAuthParams();

        let sendTarget: QuickAskTargetRef | undefined;
        let effectiveSessionId: string | null | undefined = req.sessionId;

        if (req.target?.kind === "new-session") {
          const managerId = req.target.id && req.target.id !== "new-session" ? req.target.id : "manager";
          effectiveSessionId = await createFreshOperatorSession(auth, req.text, currentLocale, managerId);
          sendTarget = { kind: "manager", id: managerId };
        } else if (req.target?.kind === "session") {
          const managerId = req.target.id || "manager";
          effectiveSessionId = req.target.sessionId || req.sessionId || null;
          sendTarget = { kind: "manager", id: managerId };
        } else if (req.target?.kind === "specialist" && req.target.specialistId) {
          effectiveSessionId = req.target.sessionId || req.sessionId || null;
          sendTarget = {
            kind: "specialist",
            specialistId: req.target.specialistId,
            projectId: req.target.projectId ?? null,
          };
        } else if (req.target?.kind === "live_worker" && req.target.dispatchId) {
          effectiveSessionId = null;
          sendTarget = {
            kind: "live_worker",
            dispatchId: req.target.dispatchId,
          };
        } else if (req.target) {
          sendTarget = {
            kind: req.target.kind === "planner" || req.target.kind === "task" ? req.target.kind : "manager",
            id: req.target.id,
            taskId: req.target.taskId,
          };
        }

        const sendRes = await sendQuickAskMessage({
          ...auth,
          text: req.text,
          target: sendTarget,
          sessionId: effectiveSessionId,
          delivery: req.delivery,
          attachments: req.attachments,
        });
        if (req.openMainAfter) {
          if (req.target?.kind === "planner" && req.target.taskId) {
            navigateMainWindowToHash(`#tasks/${encodeURIComponent(req.target.taskId)}`);
          } else if (req.target?.kind === "session" && req.target.taskId) {
            navigateMainWindowToHash(`#work/task/${encodeURIComponent(req.target.taskId)}`);
          } else if (req.target?.kind === "specialist" && req.target.specialistId) {
            navigateMainWindowToHash(
              buildSpecialistPopoutHash(req.target.specialistId, req.target.projectId),
            );
          } else {
            showAndFocusMainWindow();
          }
        }
        return {
          ok: true,
          sessionId: sendRes.sessionId || effectiveSessionId || null,
          messageId: sendRes.messageId || null,
          correlationId: sendRes.correlationId || null,
        };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle(
    "looper-shell:quick-ask-watch-reply",
    async (event, input: { correlationId?: string }) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-watch-reply");
      }
      const correlationId =
        typeof input?.correlationId === "string" ? input.correlationId.trim() : "";
      if (!correlationId) {
        return { ok: false, error: "Missing correlationId" };
      }
      stopQuickAskReplyStream();
      const mySeq = ++quickAskReplyStreamSeq;
      const serverGen = activeServerGeneration;
      const runId = `qa-stream-${mySeq}`;
      const sender = event.sender;
      try {
        const auth = await getActiveServerAuthParams();
        const windowAlive =
          !sender.isDestroyed() &&
          quickAskWindow !== null &&
          !quickAskWindow.isDestroyed() &&
          quickAskWindow.isVisible();
        if (
          mySeq !== quickAskReplyStreamSeq ||
          serverGen !== activeServerGeneration ||
          !windowAlive
        ) {
          return { ok: false, error: "Watch cancelled" };
        }
        let streamAbort: (() => void) | null = null;
        let abortedBeforeReady = false;
        activeQuickAskReplyStream = {
          runId,
          abort: () => {
            abortedBeforeReady = true;
            streamAbort?.();
          },
        };
        const emit = (payload: Record<string, unknown>) => {
          if (
            activeQuickAskReplyStream?.runId !== runId ||
            mySeq !== quickAskReplyStreamSeq ||
            serverGen !== activeServerGeneration
          ) {
            return;
          }
          if (!sender.isDestroyed()) {
            sender.send("looper-shell:quick-ask-reply-event", { runId, ...payload });
          }
        };
        const stream = streamOperatorReplyEvents({
          baseUrl: auth.baseUrl,
          correlationId,
          bearerToken: auth.bearerToken,
          cookieHeader: auth.cookieHeader,
          pinnedSha256: auth.pinnedSha256,
          onEvent: (ev) => {
            emit({
              type: ev.type,
              event: ev.event,
              id: ev.id,
              data: ev.data,
            });
          },
          onError: (err) => {
            emit({
              type: "stream.error",
              event: "stream.error",
              error: err.message,
            });
            if (activeQuickAskReplyStream?.runId === runId) {
              activeQuickAskReplyStream = null;
            }
          },
          onEnd: () => {
            emit({
              type: "stream.end",
              event: "stream.end",
            });
            if (activeQuickAskReplyStream?.runId === runId) {
              activeQuickAskReplyStream = null;
            }
          },
        });
        streamAbort = stream.abort;
        if (abortedBeforeReady) {
          stream.abort();
        }
        return { ok: true, runId };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle("looper-shell:quick-ask-stop-watch", (event) => {
    if (!isTrustedShellSender(event.sender)) {
      throw new Error("Unauthorized sender for looper-shell:quick-ask-stop-watch");
    }
    stopQuickAskReplyStream();
  });

  ipcMain.handle(
    "looper-shell:quick-ask-live-workers",
    async (event, taskId: string) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-live-workers");
      }
      const cleanTaskId = typeof taskId === "string" ? taskId.trim() : "";
      if (!cleanTaskId) {
        return {
          ok: true,
          supported: false,
          taskId: "",
          coordinatorMode: null,
          coordinatorSessionKey: null,
          reviewEnabled: false,
          globalReviewEnabled: false,
          taskReviewOverride: null,
          workers: [],
        };
      }
      try {
        const auth = await getActiveServerAuthParams();
        const result = await fetchLiveWorkers({ ...auth, taskId: cleanTaskId });
        const concernCount = result.consensus?.openConcerns.length ?? 0;
        if (concernCount > 0) {
          latestConsensusConcernsByTask.set(cleanTaskId, concernCount);
        } else {
          latestConsensusConcernsByTask.delete(cleanTaskId);
        }
        updateTrayMenu();
        return { ok: true, ...result };
      } catch (err) {
        return {
          ok: false,
          supported: false,
          taskId: cleanTaskId,
          coordinatorMode: null,
          coordinatorSessionKey: null,
          reviewEnabled: false,
          globalReviewEnabled: false,
          taskReviewOverride: null,
          workers: [],
          error: err instanceof Error ? err.message : String(err),
        };
      }
    },
  );

  ipcMain.handle(
    "looper-shell:quick-ask-live-worker-send",
    async (
      event,
      input: { taskId: string; to: string; body: string; interrupt?: boolean },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-live-worker-send");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const isInterrupt = Boolean(input?.interrupt);
        const result = await sendLiveWorkerMessage({
          ...auth,
          taskId: input?.taskId ?? "",
          to: input?.to ?? "",
          body: input?.body ?? "",
          delivery: isInterrupt ? "interrupt" : "steer",
          interrupt: isInterrupt,
        });
        return { ok: true, result };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle(
    "looper-shell:quick-ask-set-review",
    async (
      event,
      input: { taskId?: string; enabled: boolean; applyGlobally?: boolean },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:quick-ask-set-review");
      }
      try {
        const auth = await getActiveServerAuthParams();
        const result = await setLiveWorkersReview({
          ...auth,
          taskId: input?.taskId,
          enabled: Boolean(input?.enabled),
          applyGlobally: input?.applyGlobally,
        });
        return { ok: true, result };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle(
    "looper-shell:open-popout-route",
    async (
      event,
      input: { routeHash?: string; key?: string; title?: string },
    ) => {
      if (!isTrustedShellSender(event.sender)) {
        throw new Error("Unauthorized sender for looper-shell:open-popout-route");
      }
      const routeHash = typeof input?.routeHash === "string" ? input.routeHash.trim() : "#work";
      const key =
        typeof input?.key === "string" && input.key.trim()
          ? input.key.trim()
          : derivePopoutKeyFromHash(routeHash);
      return openRegisteredPopoutWindow({
        key,
        routeHash,
        title: typeof input?.title === "string" ? input.title : undefined,
      });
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
      applyNativeTheme(pref, getAppearanceFilePath());
    }
  });

  ipcMain.handle("looper-desktop:set-locale", (_event, next: DesktopLocale) => {
    if (next === "zh" || next === "en") {
      applyDesktopLocale(next, {
        persistPath: getAppearanceFilePath(),
        syncWorkspace: true,
      });
    }
  });

  ipcMain.handle(
    "looper-desktop:pop-out-window",
    async (_event, options?: { hash?: string; title?: string }) => {
      return openPopOutWindow(options);
    },
  );

  ipcMain.handle(
    "looper-desktop:open-popout",
    async (
      event,
      payload?: { key?: string; routeHash?: string; title?: string },
    ) => {
      if (!isAuthorizedWorkspaceSender(event.sender)) {
        return { ok: false, error: "Unauthorized pop-out request sender" };
      }
      if (!payload || typeof payload !== "object") {
        return { ok: false, error: "Invalid pop-out payload" };
      }
      const key = typeof payload.key === "string" ? payload.key : "";
      const routeHash = typeof payload.routeHash === "string" ? payload.routeHash : "";
      const title = typeof payload.title === "string" ? payload.title : undefined;
      return openRegisteredPopoutWindow({ key, routeHash, title });
    },
  );

  const terminalManager = new DesktopTerminalManager({
    onData: (sessionId, data) => {
      if (workspaceView && !workspaceView.webContents.isDestroyed()) {
        workspaceView.webContents.send("looper-desktop:terminal-data", { sessionId, data });
      }
      for (const win of popOutWindows) {
        if (!win.isDestroyed() && !win.webContents.isDestroyed()) {
          win.webContents.send("looper-desktop:terminal-data", { sessionId, data });
        }
      }
    },
    onExit: (sessionId, code) => {
      if (workspaceView && !workspaceView.webContents.isDestroyed()) {
        workspaceView.webContents.send("looper-desktop:terminal-exit", { sessionId, code });
      }
      for (const win of popOutWindows) {
        if (!win.isDestroyed() && !win.webContents.isDestroyed()) {
          win.webContents.send("looper-desktop:terminal-exit", { sessionId, code });
        }
      }
    },
  });
  sharedTerminalManager = terminalManager;

  app.on("before-quit", () => {
    terminalManager.closeAll();
  });

  ipcMain.handle("looper-desktop:get-presence", () => {
    return currentPresenceSnapshot();
  });

  ipcMain.handle("looper-desktop:set-streaming-active", (event, active: boolean) => {
    if (!isAuthorizedWorkspaceSender(event.sender)) return;
    let targetId = "main-workspace";
    for (const [winId, win] of popOutWindowById.entries()) {
      if (!win.isDestroyed() && win.webContents.id === event.sender.id) {
        targetId = `popout-${winId}`;
        break;
      }
    }
    if (active) {
      throttlingManager.acquireLease(targetId, "renderer-stream");
    } else {
      throttlingManager.releaseLease(targetId, "renderer-stream");
    }
  });

  ipcMain.handle(
    "looper-desktop:terminal-open",
    (_event, cwd: string, options?: { key?: string; reuse?: boolean }) => {
      const active = getActiveServer();
      if (active.kind !== "local") {
        return { ok: false, error: "Built-in terminal is only available on the Local Looper server" };
      }
      try {
        const info = terminalManager.open(cwd, {
          key: typeof options?.key === "string" ? options.key : undefined,
          reuse: typeof options?.reuse === "boolean" ? options.reuse : undefined,
        });
        return {
          ok: true,
          sessionId: info.sessionId,
          cwd: info.cwd,
          reused: info.reused === true,
          buffer: info.buffer ?? "",
        };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

  ipcMain.handle("looper-desktop:terminal-write", (_event, sessionId: string, data: string) => {
    return terminalManager.write(sessionId, data);
  });

  ipcMain.handle(
    "looper-desktop:terminal-resize",
    (_event, sessionId: string, cols: number, rows: number) => {
      return terminalManager.resize(sessionId, cols, rows);
    },
  );

  ipcMain.handle("looper-desktop:terminal-close", (_event, sessionId: string) => {
    return terminalManager.close(sessionId);
  });

  ipcMain.handle(
    "looper-desktop:terminal-open-remote",
    (
      event,
      options: {
        sshHost: string;
        remoteWorkdir: string;
        key?: string;
        reuse?: boolean;
        allowedSshHosts?: string[];
      },
    ) => {
      if (!isAuthorizedWorkspaceSender(event.sender)) {
        return { ok: false, error: "Unauthorized sender for remote terminal" };
      }
      const active = getActiveServer();
      if (active.kind !== "local") {
        return { ok: false, error: "Built-in terminal is only available on the Local Looper server" };
      }
      try {
        const info = terminalManager.openRemoteSsh({
          sshHost: String(options?.sshHost ?? ""),
          remoteWorkdir: String(options?.remoteWorkdir ?? ""),
          key: typeof options?.key === "string" ? options.key : undefined,
          reuse: typeof options?.reuse === "boolean" ? options.reuse : undefined,
          allowedSshHosts: Array.isArray(options?.allowedSshHosts)
            ? options.allowedSshHosts.filter((h): h is string => typeof h === "string")
            : undefined,
        });
        return {
          ok: true,
          sessionId: info.sessionId,
          cwd: info.cwd,
          remoteHost: info.remoteHost,
          reused: info.reused === true,
          buffer: info.buffer ?? "",
        };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : String(err) };
      }
    },
  );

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

  registerDesktopDoctorIpc({
    ipcMain,
    getActiveServer,
    desktopServiceManager,
    openExternal: (url) => shell.openExternal(url),
    onServiceRunningChange: (running) => {
      latestDesktopServiceRunning = running;
      updateTrayMenu();
    },
  });

  registerBotCollabIpc({
    ipcMain,
    isTrustedShellSender,
    getActiveServerAuthParams,
    onSummaryUpdated: (summary) => {
      latestBotCollabSummary = summary;
      if (process.platform === "darwin" && app.dock) {
        const nextCount = getCurrentNeedsYouCount();
        app.dock.setBadge(latestSummary.reachable && nextCount > 0 ? String(nextCount) : "");
      }
      updateTrayMenu();
      broadcastShellState();
    },
  });

  registerWorkbenchIpc({
    ipcMain,
    isTrustedShellSender,
    getActiveServerAuthParams,
    onOpenCommandPalette: openWorkbenchCommandPalette,
    onFocusPane: focusWorkbenchPane,
    onJumpToWorktreeDiff: jumpToWorkbenchWorktreeDiff,
    onOpenDashboard: openWorkbenchDashboard,
    onOpenTaskDetail: openWorkbenchTaskDetail,
  });

  // Track A embedded shared browser — strictly gated to Local Looper server workspace views.
  const ensureEmbeddedBrowserManager = (): EmbeddedBrowserManager => {
    if (!embeddedBrowserManager) {
      embeddedBrowserManager = new EmbeddedBrowserManager({
        chromeHeightOffset: CHROME_HEIGHT,
        getHostWindow: () =>
          mainWindow
            ? {
                isDestroyed: () => !mainWindow || mainWindow.isDestroyed(),
                contentView: {
                  addChildView: (view) => mainWindow?.contentView.addChildView(view as WebContentsView),
                  removeChildView: (view) =>
                    mainWindow?.contentView.removeChildView(view as WebContentsView),
                },
              }
            : null,
        getSessionForPartition: (partitionName) => session.fromPartition(partitionName),
        createView: (webPreferences) => new WebContentsView({ webPreferences }),
        onTabEvent: (ev) => {
          if (workspaceView && !workspaceView.webContents.isDestroyed()) {
            workspaceView.webContents.send("looper-desktop:browser-tab-event", ev);
          }
        },
        onRemotePreviewTeardown: async (meta) => {
          try {
            const auth = await getActiveServerAuthParams();
            await stopRemotePortForward(auth, { forwardId: meta.forwardId });
          } catch {
            // Best-effort teardown when closing a remote preview tab or window.
          }
        },
      });
    }
    return embeddedBrowserManager;
  };

  registerEmbeddedBrowserIpc({
    ipcMain,
    isAuthorizedWorkspaceSender,
    isLocalServer: () => getActiveServer().kind === "local",
    getManager: () => embeddedBrowserManager,
    ensureManager: ensureEmbeddedBrowserManager,
    resolveRuntimeRoot,
    getActiveServerAuthParams,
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
        void handleDeepLinkUri(uri);
      }
    });
  }
}

app.on("open-url", (event, url) => {
  event.preventDefault();
  if (app.isReady() && serverStore) {
    void handleDeepLinkUri(url);
  } else {
    pendingDeepLinkUri = url;
  }
});

app.on("before-quit", (event) => {
  if (
    !IS_HEADLESS_MODE &&
    !quitConfirmedByUser &&
    standaloneEngine?.isAvailable() &&
    standaloneEngine.getState().mode === "standalone"
  ) {
    const policy: AppQuitPolicy = standaloneEngine.getState().quitPolicy;
    if (policy === "stop_engine") {
      event.preventDefault();
      quitConfirmedByUser = true;
      void standaloneEngine.stopEngine().catch(() => {}).finally(() => app.quit());
      return;
    }
    if (policy === "ask") {
      event.preventDefault();
      void promptStandaloneQuitDecision();
      return;
    }
  }

  persistOpenPopoutWindowsSnapshot();
  isQuitting = true;
  if (mainWindowReadyFallbackTimer) {
    clearTimeout(mainWindowReadyFallbackTimer);
    mainWindowReadyFallbackTimer = null;
  }
  startupDeferralQueue?.dispose();
  startupDeferralQueue = null;
  flushMainWindowState();
  for (const entry of popoutRegistry.list()) {
    const win = popOutWindowById.get(entry.windowId);
    if (win) {
      flushPopoutBoundsForWindow(entry.windowId, entry.key, win);
    }
  }
  clearOfflineRetry();
  clearTrayRefreshDebounce();
  stopQuickAskReplyStream();
  if (mainSseClient) {
    mainSseClient.stop();
    mainSseClient = null;
  }
  stopFallbackPolling();
  embeddedBrowserManager?.dispose();
  embeddedBrowserManager = null;
  shortcutManager?.dispose();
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

async function promptStandaloneQuitDecision(): Promise<void> {
  if (!standaloneEngine) {
    quitConfirmedByUser = true;
    app.quit();
    return;
  }
  const activeHint =
    latestSummary.runningTasks > 0
      ? tx(
          `当前有 ${latestSummary.runningTasks} 个任务正在后台运行。`,
          `There are currently ${latestSummary.runningTasks} running task(s).`,
        )
      : tx(
          "后台引擎会继续保持定时任务、飞书/Telegram 渠道与远端访问在线。",
          "Keeping the engine running preserves schedules, channels, and remote access.",
        );

  const res = await dialog.showMessageBox({
    type: "question",
    title: tx("退出 Looper", "Quit Looper"),
    message: tx("退出桌面界面时如何处理内嵌 Looper 引擎？", "Keep the embedded Looper engine running after quitting?"),
    detail: activeHint,
    buttons: [
      tx("仅退出界面（保持后台运行）", "Quit UI Only (Keep Engine Running)"),
      tx("停止引擎并完全退出", "Stop Engine & Quit"),
      tx("取消", "Cancel"),
    ],
    defaultId: 0,
    cancelId: 2,
    checkboxLabel: tx("记住我的选择（可在菜单中更改）", "Remember my choice (changeable in menu)"),
    checkboxChecked: false,
  });

  if (res.response === 2) {
    return;
  }
  if (res.response === 0) {
    if (res.checkboxChecked) {
      standaloneEngine.setQuitPolicy("keep_running");
    }
    quitConfirmedByUser = true;
    app.quit();
    return;
  }
  if (res.checkboxChecked) {
    standaloneEngine.setQuitPolicy("stop_engine");
  }
  quitConfirmedByUser = true;
  await standaloneEngine.stopEngine().catch(() => {});
  app.quit();
}

async function restartStandaloneAndAttach(): Promise<{ ok: boolean; error?: string }> {
  if (!standaloneEngine) {
    return { ok: false, error: "Standalone engine not initialized" };
  }
  await showOfflineStatusPage();
  try {
    await standaloneEngine.restartEngine();
    await attachActiveServer();
    return { ok: true };
  } catch (err) {
    await showOfflineStatusPage();
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

async function handleStandaloneModeChoice(
  mode: EngineMode,
): Promise<{ ok: boolean; error?: string; snapshot?: ReturnType<StandaloneEngineManager["getSnapshot"]> | null }> {
  if (!standaloneEngine) {
    return { ok: false, error: "Standalone engine unavailable" };
  }
  standaloneEngine.setMode(mode, { isolatedHttpPort: standaloneAvoidDefaultPort });
  if (mode === "external_local") {
    destroyOfflineStatusView();
    await attachActiveServer();
    return { ok: true, snapshot: standaloneEngine.getSnapshot() };
  }
  await showOfflineStatusPage();
  try {
    await standaloneEngine.startOrUpgradeEngine({
      avoidDefaultHttpPort: standaloneAvoidDefaultPort,
    });
    await attachActiveServer();
    return { ok: true, snapshot: standaloneEngine.getSnapshot() };
  } catch (err) {
    await showOfflineStatusPage();
    return {
      ok: false,
      error: err instanceof Error ? err.message : String(err),
      snapshot: standaloneEngine.getSnapshot(),
    };
  }
}

async function handleExportStandaloneDiagnosticsInteractive(): Promise<{
  ok: boolean;
  path?: string;
  error?: string;
}> {
  if (!standaloneEngine) {
    return { ok: false, error: "Standalone engine unavailable" };
  }
  const stamp = new Date().toISOString().replaceAll(":", "-").slice(0, 19);
  const saveRes = await dialog.showSaveDialog({
    title: tx("导出 Looper 诊断包", "Export Looper Diagnostics"),
    defaultPath: path.join(os.homedir(), "Desktop", `looper-diagnostics-${stamp}.zip`),
    filters: [{ name: "ZIP Archive", extensions: ["zip"] }],
  });
  if (saveRes.canceled || !saveRes.filePath) {
    return { ok: false, error: "Canceled" };
  }
  return standaloneEngine.exportSanitizedDiagnostics(saveRes.filePath);
}

async function handleInstallStandaloneCliInteractive(): Promise<void> {
  if (!standaloneEngine) return;
  let result = standaloneEngine.installCliSymlinks({ force: false });
  if (!result.ok && result.conflicts.length > 0) {
    const confirm = await dialog.showMessageBox({
      type: "warning",
      title: tx("命令行工具已存在", "Existing CLI Binaries Detected"),
      message: tx(
        "检测到 ~/.local/bin 中已有 looper / loopercli：",
        "Existing looper / loopercli binaries were found in ~/.local/bin:",
      ),
      detail: result.conflicts.join("\n"),
      buttons: [tx("覆盖并指向 Standalone", "Overwrite with Standalone"), tx("取消", "Cancel")],
      defaultId: 1,
      cancelId: 1,
    });
    if (confirm.response === 0) {
      result = standaloneEngine.installCliSymlinks({ force: true });
    } else {
      return;
    }
  }
  await dialog.showMessageBox({
    type: result.ok ? "info" : "error",
    title: tx("安装命令行工具", "Install CLI Tools"),
    message: result.ok
      ? tx("已安装 looper 与 loopercli 到 ~/.local/bin", "Installed looper and loopercli into ~/.local/bin")
      : tx("安装失败", "Installation Failed"),
    detail: result.ok ? result.installedPaths.join("\n") : (result.error ?? ""),
  });
}

async function bootstrapStandaloneBeforeAttach(): Promise<boolean> {
  if (!standaloneEngine || !standaloneEngine.isAvailable()) {
    return true;
  }
  const active = getActiveServer();
  if (active.kind !== "local") {
    return true;
  }

  if (!IS_HEADLESS_MODE && !process.defaultApp && isRunningFromReadOnlyVolume(process.execPath)) {
    void dialog.showMessageBox({
      type: "info",
      title: tx("建议移入应用程序文件夹", "Move Looper to Applications"),
      message: tx(
        "检测到 Looper 正从只读磁盘映像运行，建议先将其拖入「应用程序 (/Applications)」文件夹。",
        "Looper is running from a read-only disk image. Move Looper.app into /Applications for stable permissions and updates.",
      ),
    });
  }

  const currentMode = standaloneEngine.getState().mode;
  if (currentMode === "external_local") {
    return true;
  }

  if (currentMode === "unconfigured") {
    await showOfflineStatusPage();
    const probe = await standaloneEngine.probeExistingExternalLocal();
    if (probe.reachable || probe.hasConfig) {
      standaloneAvoidDefaultPort = true;
      standaloneEngine.markAwaitingModeChoice(probe.url);
      return false;
    }
    standaloneEngine.setMode("standalone", { isolatedHttpPort: false });
  }

  await showOfflineStatusPage();
  try {
    await standaloneEngine.startOrUpgradeEngine({
      avoidDefaultHttpPort: standaloneAvoidDefaultPort,
    });
    return true;
  } catch {
    await showOfflineStatusPage();
    return false;
  }
}

async function runStandaloneSmokeTestAndExit(): Promise<void> {
  const timer = setTimeout(() => {
    console.error(JSON.stringify({ ok: false, error: "Standalone smoke test timed out after 150s" }));
    app.exit(1);
  }, 150_000);

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "looper standalone smoke "));
  const appSupportRoot = path.join(tmpRoot, "Library", "Application Support", "Looper");
  // Short runtimeRoot under /tmp keeps keeper sockets within macOS's 103-byte sun_path limit
  // while still exercising spaces in appSupportRoot (runtimes/, pgdata/, ops.toml).
  const shortRuntimeRoot = path.join("/tmp", `lpr-smk-${process.pid}`);
  fs.rmSync(shortRuntimeRoot, { recursive: true, force: true });
  const bundledRuntimeDir = locateBundledRuntimeDir({
    resourcesPath: process.resourcesPath,
    devFallbackDir: path.resolve(__dirname, "..", "..", "build", "runtime-bundle"),
  });

  if (!bundledRuntimeDir) {
    clearTimeout(timer);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
    console.error(JSON.stringify({ ok: false, error: "No standalone runtime-bundle found" }));
    app.exit(1);
    return;
  }

  const paths = resolveStandalonePaths({
    homeDir: tmpRoot,
    appSupportRoot,
    runtimeRoot: shortRuntimeRoot,
    env: { HOME: tmpRoot },
  });
  const smokeEngine = new StandaloneEngineManager({
    bundledRuntimeDir,
    paths,
    homeDir: tmpRoot,
    useLaunchd: false,
    env: { HOME: tmpRoot, PATH: "/usr/bin:/bin" },
  });
  standaloneEngine = smokeEngine;

  const cleanup = () => {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
    fs.rmSync(shortRuntimeRoot, { recursive: true, force: true });
  };

  try {
    const startedAt = Date.now();
    const snap = await smokeEngine.startOrUpgradeEngine({ avoidDefaultHttpPort: true });
    const bootMs = Date.now() - startedAt;
    const localUrl = discoverLocalServerUrl(smokeEngine.getActiveLocalRuntimeRoot());
    serverStore?.setLocalUrl(localUrl);
    const attached = await attachActiveServer();
    const summary = await pollSummaryNow();
    await smokeEngine.stopEngine();

    clearTimeout(timer);
    const report = {
      ok: snap.pgHealthy && snap.serveHealthy && summary.reachable && attached.authenticated,
      bootMs,
      bundleId: snap.activeBundleId,
      pgPort: snap.pgPort,
      httpPort: snap.httpPort,
      runtimeRoot: paths.runtimeRoot,
      url: localUrl,
      authenticated: attached.authenticated,
      version: summary.version,
    };
    console.log(JSON.stringify(report, null, 2));
    cleanup();
    app.exit(report.ok ? 0 : 1);
  } catch (err) {
    clearTimeout(timer);
    await smokeEngine.stopEngine().catch(() => {});
    const serveLog = path.join(paths.runtimeRoot, "logs", "serve.log");
    const pgLog = paths.postgresLogFile;
    console.error(
      JSON.stringify(
        {
          ok: false,
          error: err instanceof Error ? err.message : String(err),
          pgLogTail: fs.existsSync(pgLog) ? fs.readFileSync(pgLog, "utf8").slice(-1500) : "",
          serveLogTail: fs.existsSync(serveLog) ? fs.readFileSync(serveLog, "utf8").slice(-1500) : "",
        },
        null,
        2,
      ),
    );
    cleanup();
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

  const bundledRuntimeDir = locateBundledRuntimeDir({
    resourcesPath: process.resourcesPath,
    devFallbackDir: path.resolve(__dirname, "..", "..", "build", "runtime-bundle"),
  });
  if (!IS_STANDALONE_SMOKE_TEST) {
    standaloneEngine = new StandaloneEngineManager({
      bundledRuntimeDir,
      onStateChange: () => {
        broadcastShellState();
      },
    });
  }

  const localUrl = discoverLocalServerUrl(getActiveLocalRuntimeRoot());
  const appearancePath = getAppearanceFilePath();
  if (!IS_HEADLESS_MODE) {
    const appearance = loadAppearanceConfig(appearancePath);
    themePreference = appearance.themePreference;
    nativeTheme.themeSource = themePreference;
    persistedLocale = appearance.locale;
    preferredIdeApp = appearance.preferredIdeApp;
    currentLocale = appearance.locale ?? resolveDefaultDesktopLocale(app.getLocale());
  } else {
    currentLocale = resolveDefaultDesktopLocale(app.getLocale());
  }
  nativeTheme.on("updated", () => {
    if (themePreference === "system") {
      applyNativeTheme("system");
    } else if (tray && currentTrayIconVariant === "attention") {
      tray.setImage(createTrayIcon("attention"));
    }
  });

  const storePath = IS_HEADLESS_MODE
    ? path.join(os.tmpdir(), `looper-desktop-smoke-${process.pid}.json`)
    : path.join(app.getPath("userData"), "servers.json");
  serverStore = new ServerStore(storePath, localUrl);
  shortcutManager = new GlobalShortcutManager({
    store: new ShortcutStore(getShortcutsFilePath()),
    adapter: globalShortcut,
    onQuickAsk: openQuickAskWindow,
    onToggleWorkbench: toggleMainWindow,
    skipOsRegistration: IS_HEADLESS_MODE,
    onChange: (state) => {
      broadcastShortcutState(state);
    },
  });

  startupDeferralQueue = new StartupDeferralQueue({
    onError: (label, err) => {
      console.error(`[startup-defer] task "${label}" failed:`, err);
    },
  });

  setupApplicationMenu();
  registerIpcHandlers();
  createMainWindow();

  if (SCREENSHOT_DIR) {
    await runScreenshotCaptureAndExit(SCREENSHOT_DIR);
    return;
  }

  if (IS_STANDALONE_SMOKE_TEST) {
    await runStandaloneSmokeTestAndExit();
    return;
  }

  if (IS_SMOKE_TEST) {
    await runSmokeTestAndExit();
    return;
  }

  // Defer non-critical startup work until after the first main window becomes ready-to-show,
  // chained via setImmediate so first paint stays unblocked.
  startupDeferralQueue.enqueue("tray-init", () => {
    if (isQuitting || tray) return;
    currentTrayIconVariant = "normal";
    tray = new Tray(createTrayIcon("normal"));
    updateTrayMenu();
  });

  startupDeferralQueue.enqueue("global-shortcuts", () => {
    if (isQuitting || !shortcutManager) return;
    const initialShortcutState = shortcutManager.initialize();
    broadcastShortcutState(initialShortcutState);
  });

  startupDeferralQueue.enqueue("presence-power-monitor", () => {
    if (isQuitting) return;
    powerMonitor.on("suspend", () => {
      systemLockedOrSuspended = true;
      broadcastPresenceSnapshot();
    });
    powerMonitor.on("lock-screen", () => {
      systemLockedOrSuspended = true;
      broadcastPresenceSnapshot();
    });
    powerMonitor.on("resume", () => {
      systemLockedOrSuspended = false;
      broadcastPresenceSnapshot();
      mainSseClient?.handleSystemResume();
    });
    powerMonitor.on("unlock-screen", () => {
      systemLockedOrSuspended = false;
      broadcastPresenceSnapshot();
    });
  });

  const initialUri = pendingDeepLinkUri || extractPairingUriFromArgv(process.argv);
  if (initialUri) {
    pendingDeepLinkUri = null;
    const initialDeepLink = parseLooperDeepLink(initialUri);
    if (initialDeepLink) {
      const shouldAttach = await bootstrapStandaloneBeforeAttach();
      if (shouldAttach) {
        await attachActiveServer();
      }
      await handleDeepLinkUri(initialUri);
    } else {
      await handlePairingUri(initialUri);
    }
  } else {
    const shouldAttach = await bootstrapStandaloneBeforeAttach();
    if (shouldAttach) {
      await attachActiveServer();
    }
  }

  startupDeferralQueue.enqueue("sse-and-fallback-polling", () => {
    if (isQuitting) return;
    ensureMainSseClientStarted(false);
    ensureFallbackPolling();
  });

  startupDeferralQueue.enqueue("restore-popout-windows", async () => {
    await restorePersistedPopoutWindows();
  });
});
