import { contextBridge, ipcRenderer, webUtils } from "electron";
import type {
  ContextSnapLocale,
  ContextSnapPayload,
  ContextSnapSelection,
} from "../core/context-snap";
import type {
  CloseDirectChatResult,
  LiveWorkerConsensus,
  LiveWorkerConsensusConcern,
  LiveWorkerSeatItem,
  LiveWorkerSendResult,
  LiveWorkersListResult,
  LiveWorkersSetReviewResult,
  ResidentSpecialistItem,
  TaskCollaborationScorecard,
} from "../core/live-workers";

export type {
  CloseDirectChatResult,
  ContextSnapLocale,
  ContextSnapPayload,
  ContextSnapSelection,
  LiveWorkerConsensus,
  LiveWorkerConsensusConcern,
  LiveWorkerSeatItem,
  LiveWorkerSendResult,
  LiveWorkersListResult,
  LiveWorkersSetReviewResult,
  ResidentSpecialistItem,
  TaskCollaborationScorecard,
};
import type { EngineSnapshot, InstallCliSymlinksResult } from "../core/standalone-engine";
import type { AppQuitPolicy, EngineMode } from "../core/standalone-state";
import type {
  FleetPulseSessionItem,
  FleetPulseSnapshot,
  FleetPulseSummary,
  FleetPulseWorkerItem,
  FleetSessionTreeGroup,
  FleetWorkerTreeNode,
} from "../core/fleet-pulse";
import type {
  CreatedManagerSessionResult,
  ReassignBotResult,
  RerouteSessionResult,
  SessionRouteEventItem,
} from "../core/session-routing";
import type { WorktreeAppId } from "../core/worktree-opener";
import type {
  WorkItem,
  WorkItemAnswerInput,
  WorkItemAnswerResult,
  WorkItemGetResult,
  WorkItemListResult,
  WorkItemMutationResult,
  WorkItemStatus,
  WorkItemVia,
  WorkItemWakeSourceKind,
} from "../core/work-items";
import type {
  AutomationDefinition,
  AutomationGetResult,
  AutomationKind,
  AutomationListResult,
  AutomationRun,
  WatchPrCompanion,
  WatchPrResult,
} from "../core/automations";
import type {
  ContractGatesReadOnlySummary,
  DecisionLedgerEntry,
  MergePreapproval,
  RepoMergePolicy,
} from "../core/contract-gates";
import type {
  IntelligenceHealthSummary,
  ModeCDoctorCheckSummary,
  ModeCDoctorSummary,
} from "../core/intelligence-health";
import type {
  BotCollabSummaryResult,
  BotDirectoryEntry,
  BotDirectoryListResult,
  BotGroupRoom,
  BotGroupRoomMember,
  BotGroupRoomMessage,
  BotGroupRoomRole,
  BotGroupRoomStatus,
  BotMailCloseResult,
  BotMailMessage,
  BotMailMessageKind,
  BotMailReplyInput,
  BotMailReplyResult,
  BotMailSendInput,
  BotMailSendResult,
  BotMailSettings,
  BotMailThread,
  BotMailThreadGetResult,
  BotMailThreadKind,
  BotMailThreadStatus,
  BotMailThreadsListResult,
  BotRoomGetResult,
  BotRoomPostInput,
  BotRoomPostResult,
  BotRoomSettings,
  BotRoomsListResult,
} from "../main/ipc-bot-collab";
import type {
  DashboardViewMode,
  RemotePortForwardInfo,
  RemotePortForwardListInput,
  RemotePortForwardListResult,
  RemotePortForwardStartInput,
  RemotePortForwardStartResult,
  RemotePortForwardStopInput,
  RemotePortForwardStopResult,
  TaskInspectorTab,
  WorkbenchFocusPaneInput,
  WorkbenchJumpToDiffInput,
  WorkbenchOpenDashboardInput,
  WorkbenchOpenTaskDetailInput,
  WorkbenchQuickSteerInput,
  WorkbenchQuickSteerResult,
  WorktreeDiffFileSummary,
  WorktreeDiffSummaryInput,
  WorktreeDiffSummaryResult,
} from "../main/ipc-workbench";
import {
  type ExtractedShellVisualsResult,
  type ShellInlineVisualSpec,
  buildSafeShellVisualSrcDoc,
  extractInlineVisualBlocks,
  parseSafeVisualResizeEvent,
} from "../core/inline-visual-bridge";

export type {
  AppQuitPolicy,
  AutomationDefinition,
  AutomationGetResult,
  AutomationKind,
  AutomationListResult,
  AutomationRun,
  BotCollabSummaryResult,
  BotDirectoryEntry,
  BotDirectoryListResult,
  BotGroupRoom,
  BotGroupRoomMember,
  BotGroupRoomMessage,
  BotGroupRoomRole,
  BotGroupRoomStatus,
  BotMailCloseResult,
  BotMailMessage,
  BotMailMessageKind,
  BotMailReplyInput,
  BotMailReplyResult,
  BotMailSendInput,
  BotMailSendResult,
  BotMailSettings,
  BotMailThread,
  BotMailThreadGetResult,
  BotMailThreadKind,
  BotMailThreadStatus,
  BotMailThreadsListResult,
  BotRoomGetResult,
  BotRoomPostInput,
  BotRoomPostResult,
  BotRoomSettings,
  BotRoomsListResult,
  ContractGatesReadOnlySummary,
  CreatedManagerSessionResult,
  DecisionLedgerEntry,
  EngineMode,
  EngineSnapshot,
  ExtractedShellVisualsResult,
  FleetPulseSessionItem,
  FleetPulseSnapshot,
  FleetPulseSummary,
  FleetPulseWorkerItem,
  FleetSessionTreeGroup,
  FleetWorkerTreeNode,
  InstallCliSymlinksResult,
  IntelligenceHealthSummary,
  MergePreapproval,
  ModeCDoctorCheckSummary,
  ModeCDoctorSummary,
  ReassignBotResult,
  RepoMergePolicy,
  RerouteSessionResult,
  SessionRouteEventItem,
  ShellInlineVisualSpec,
  WatchPrCompanion,
  WatchPrResult,
  WorkItem,
  WorkItemAnswerInput,
  WorkItemAnswerResult,
  WorkItemGetResult,
  WorkItemListResult,
  WorkItemMutationResult,
  WorkItemStatus,
  WorkItemVia,
  WorkItemWakeSourceKind,
  DashboardViewMode,
  RemotePortForwardInfo,
  RemotePortForwardListInput,
  RemotePortForwardListResult,
  RemotePortForwardStartInput,
  RemotePortForwardStartResult,
  RemotePortForwardStopInput,
  RemotePortForwardStopResult,
  TaskInspectorTab,
  WorkbenchFocusPaneInput,
  WorkbenchJumpToDiffInput,
  WorkbenchOpenDashboardInput,
  WorkbenchOpenTaskDetailInput,
  WorkbenchQuickSteerInput,
  WorkbenchQuickSteerResult,
  WorktreeAppId,
  WorktreeDiffFileSummary,
  WorktreeDiffSummaryInput,
  WorktreeDiffSummaryResult,
};

export interface ShellGatePreview {
  taskId: string;
  taskName: string;
  step: string;
  topic: string;
  question: string | null;
  options: string[];
  openedAt: string | null;
  agendaItemId: string | null;
  quickApproveOption: string | null;
  quickRejectOption?: string | null;
}

export interface QuickAskTarget {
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

export interface QuickAskLiveWorkerSendInput {
  taskId: string;
  to: string;
  body: string;
  interrupt?: boolean;
}

export interface QuickAskSetReviewInput {
  taskId?: string;
  enabled: boolean;
  applyGlobally?: boolean;
}

export interface QuickAskTargetRef {
  kind: "manager" | "planner" | "task" | "session" | "new-session" | "specialist" | "live_worker";
  id?: string;
  taskId?: string;
  sessionId?: string;
  specialistId?: string;
  projectId?: string | null;
  dispatchId?: string;
}

export interface QuickAskMessagePreview {
  messageId: string;
  role: string;
  content: string;
  createdAt: string;
}

export interface QuickAskAttachmentInput {
  filename: string;
  content_base64: string;
}

export interface DesktopRealtimeEvent {
  type: string;
  event: string;
  id: string | null;
  data: Record<string, unknown>;
}

export interface QuickAskReplyStreamEvent {
  runId: string;
  type: string;
  event: string;
  id?: string | null;
  data?: Record<string, unknown>;
  error?: string;
}

export interface QuickAskSendInput {
  text: string;
  target?: QuickAskTargetRef;
  sessionId?: string | null;
  delivery?: "steer" | "queue";
  attachments?: QuickAskAttachmentInput[];
  openMainAfter?: boolean;
}

export interface ShellShortcutPreset {
  id: string;
  accelerator: string;
  labelZh: string;
  labelEn: string;
  displayLabel: string;
  readableLabel: string;
}

export interface ShellShortcutsState {
  quickAskAccelerator: string | null;
  enabled: boolean;
  registeredAccelerator: string | null;
  registered: boolean;
  startupConflict: boolean;
  displayLabel: string;
  readableLabel: string;
  defaultDisplayLabel: string;
  workbenchAccelerator: string | null;
  presets: ShellShortcutPreset[];
  platform: string;
}

export interface ShellShortcutSetInput {
  accelerator?: string | null;
  enabled?: boolean;
}

export interface ShellShortcutUpdateResult {
  ok: boolean;
  conflict?: boolean;
  invalid?: boolean;
  rolledBack?: boolean;
  error?: string;
  errorZh?: string;
  errorEn?: string;
  state: ShellShortcutsState;
}

export interface ShellStatePayload {
  resolvedTheme: "dark" | "light";
  themePreference: "dark" | "light" | "system";
  locale: "zh" | "en";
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
  needsYouCount: number;
  waitingUserGates: ShellGatePreview[];
  waitingUserGatesTotal: number;
  needsYouWorkItems?: WorkItem[];
  needsYouWorkItemsTotal?: number;
  blockedContractGatesCount?: number;
  botCollabSummary?: BotCollabSummaryResult | null;
  preferredIdeApp?: WorktreeAppId | null;
  shortcuts?: ShellShortcutsState;
  standaloneEngine?: EngineSnapshot | null;
}

contextBridge.exposeInMainWorld("looperShell", {
  getState: (): Promise<ShellStatePayload> => ipcRenderer.invoke("looper-shell:get-state"),
  openServerMenu: (x: number, y: number): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-server-menu", x, y),
  openServiceMenu: (x: number, y: number): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-service-menu", x, y),
  openPairDialog: (): Promise<void> => ipcRenderer.invoke("looper-shell:open-pair-dialog"),
  openQuickAsk: (): Promise<void> => ipcRenderer.invoke("looper-shell:open-quick-ask"),
  openMainRoute: (hash?: string): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-main-route", hash ?? ""),
  openWorkspaceHash: (
    hash: string,
    options?: { popout?: boolean; title?: string },
  ): Promise<{ ok: boolean; reused?: boolean; windowId?: number; error?: string }> =>
    ipcRenderer.invoke("looper-shell:open-workspace-hash", hash, options ?? {}),
  createWorkspaceSession: (botId?: string): Promise<{ ok: boolean; hash: string }> =>
    ipcRenderer.invoke("looper-shell:create-workspace-session", botId ?? "manager"),
  openFleetMenu: (x: number, y: number): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-fleet-menu", x, y),
  openFleetPopover: (anchor?: { x: number; y: number }): Promise<void> =>
    ipcRenderer.invoke("looper-shell:open-fleet-popover", anchor),
  closeFleetPopover: (): Promise<void> =>
    ipcRenderer.invoke("looper-shell:close-fleet-popover"),
  openFleetItemMenu: (input: {
    x: number;
    y: number;
    routeHash: string;
    title: string;
    dirPath?: string | null;
    terminalKey?: string | null;
  }): Promise<void> => ipcRenderer.invoke("looper-shell:open-fleet-item-menu", input),
  listWorktreeApps: (): Promise<{
    isLocal: boolean;
    apps: Array<{ id: WorktreeAppId; label: string }>;
    preferredIdeApp: WorktreeAppId | null;
    preferredTerminalApp: WorktreeAppId | null;
  }> => ipcRenderer.invoke("looper-shell:list-worktree-apps"),
  setPreferredIdeApp: (
    appId: WorktreeAppId,
  ): Promise<{ ok: boolean; preferredIdeApp: WorktreeAppId | null }> =>
    ipcRenderer.invoke("looper-shell:set-preferred-ide-app", appId),
  openWorktreeInIde: (
    dirPath: string,
    appId?: WorktreeAppId,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-shell:open-worktree-ide", dirPath, appId),
  openWorktreeInTerminal: (input: {
    dirPath: string;
    appId?: WorktreeAppId;
    key?: string;
    mode?: "external" | "builtin";
    routeHash?: string;
  }): Promise<{ ok: boolean; sessionId?: string; error?: string }> =>
    ipcRenderer.invoke("looper-shell:open-worktree-terminal", input),
  getFleetPulse: (): Promise<FleetPulseSnapshot> =>
    ipcRenderer.invoke("looper-shell:get-fleet-pulse"),
  getWorktreeDiffSummary: (
    input: WorktreeDiffSummaryInput,
  ): Promise<WorktreeDiffSummaryResult> =>
    ipcRenderer.invoke("workbench:worktree-diff-summary", input),
  sendFleetQuickSteer: (
    input: WorkbenchQuickSteerInput,
  ): Promise<WorkbenchQuickSteerResult> =>
    ipcRenderer.invoke("workbench:quick-steer", input),
  jumpToWorktreeDiff: (
    input: WorkbenchJumpToDiffInput,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("workbench:jump-to-diff", input),
  openCommandPalette: (): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke("workbench:open-command-palette"),
  focusWorkbenchPane: (
    input: WorkbenchFocusPaneInput,
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("workbench:focus-pane", input),
  openTaskBoard: (
    input?: WorkbenchOpenDashboardInput,
  ): Promise<{ ok: boolean; routeHash: string }> =>
    ipcRenderer.invoke("workbench:open-dashboard", input ?? {}),
  openTaskDetail: (
    input: WorkbenchOpenTaskDetailInput,
  ): Promise<{ ok: boolean; routeHash?: string; error?: string }> =>
    ipcRenderer.invoke("workbench:open-task-detail", input),
  startRemotePortForward: (
    input: RemotePortForwardStartInput,
  ): Promise<RemotePortForwardStartResult> =>
    ipcRenderer.invoke("workbench:remote-port-forward-start", input),
  stopRemotePortForward: (
    input: RemotePortForwardStopInput,
  ): Promise<RemotePortForwardStopResult> =>
    ipcRenderer.invoke("workbench:remote-port-forward-stop", input),
  listRemotePortForwards: (
    input?: RemotePortForwardListInput,
  ): Promise<RemotePortForwardListResult> =>
    ipcRenderer.invoke("workbench:remote-port-forward-list", input ?? {}),
  getIntelligenceHealth: (forceRefresh?: boolean): Promise<IntelligenceHealthSummary> =>
    ipcRenderer.invoke("looper-shell:intelligence-health", Boolean(forceRefresh)),
  openSystemSettingsPane: (
    pane: "accessibility" | "screen_recording",
  ): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-shell:open-system-settings", pane),
  extractInlineVisualBlocks: (markdown: string): ExtractedShellVisualsResult =>
    extractInlineVisualBlocks(markdown),
  buildSafeShellVisualSrcDoc: (
    spec: Pick<ShellInlineVisualSpec, "title" | "html">,
    options: { theme: "dark" | "light"; token: string },
  ): string => buildSafeShellVisualSrcDoc(spec, options),
  parseSafeVisualResizeEvent: (data: unknown, expectedToken: string): number | null =>
    parseSafeVisualResizeEvent(data, expectedToken),
  onFleetPulse: (callback: (payload: FleetPulseSnapshot) => void): (() => void) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: FleetPulseSnapshot) => {
      callback(payload);
    };
    ipcRenderer.on("shell:fleet-pulse", listener);
    return () => ipcRenderer.removeListener("shell:fleet-pulse", listener);
  },
  openPopoutRoute: (input: {
    routeHash: string;
    key?: string;
    title?: string;
  }): Promise<{ ok: boolean; reused?: boolean; windowId?: number; error?: string }> =>
    ipcRenderer.invoke("looper-shell:open-popout-route", input),
  reloadWorkspace: (): Promise<void> => ipcRenderer.invoke("looper-shell:reload-workspace"),
  setLocale: (locale: "zh" | "en"): Promise<void> =>
    ipcRenderer.invoke("looper-desktop:set-locale", locale),
  retryLocalAttach: (): Promise<void> => ipcRenderer.invoke("looper-shell:retry-local-attach"),
  getStandaloneEngine: (): Promise<EngineSnapshot | null> =>
    ipcRenderer.invoke("looper-standalone:get-state"),
  chooseStandaloneMode: (
    mode: EngineMode,
  ): Promise<{ ok: boolean; error?: string; snapshot?: EngineSnapshot | null }> =>
    ipcRenderer.invoke("looper-standalone:choose-mode", mode),
  restartStandaloneEngine: (): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-standalone:restart"),
  stopStandaloneEngine: (): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-standalone:stop"),
  exportStandaloneDiagnostics: (): Promise<{ ok: boolean; path?: string; error?: string }> =>
    ipcRenderer.invoke("looper-standalone:export-diagnostics"),
  installStandaloneCli: (force?: boolean): Promise<InstallCliSymlinksResult> =>
    ipcRenderer.invoke("looper-standalone:install-cli", Boolean(force)),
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
  getQuickAskTargets: (): Promise<{ ok: boolean; targets: QuickAskTarget[]; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-targets"),
  createQuickAskSession: (input: {
    name?: string;
    managerId?: string;
    profileId?: string | null;
  }): Promise<{ ok: boolean; session?: CreatedManagerSessionResult; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-create-session", input),
  getQuickAskRouteEvents: (input: {
    botId?: string;
    sessionKey?: string;
    limit?: number;
  }): Promise<{ ok: boolean; supported: boolean; events: SessionRouteEventItem[]; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-route-events", input),
  reassignQuickAskSessionBot: (input: {
    fromBotId: string;
    sessionKey: string;
    toBotId: string;
    handoffSummary?: string;
  }): Promise<{ ok: boolean; result?: ReassignBotResult; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-reassign-bot", input),
  rerouteQuickAskSession: (input: {
    eventId: string;
    toBotId: string;
    targetSessionKey?: string;
    projectId?: string | null;
    handoffSummary?: string;
  }): Promise<{ ok: boolean; result?: RerouteSessionResult; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-reroute", input),
  getQuickAskLiveWorkers: (
    taskId: string,
  ): Promise<
    { ok: boolean; error?: string } & LiveWorkersListResult
  > => ipcRenderer.invoke("looper-shell:quick-ask-live-workers", taskId),
  sendQuickAskLiveWorker: (
    input: QuickAskLiveWorkerSendInput,
  ): Promise<{ ok: boolean; result?: LiveWorkerSendResult; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-live-worker-send", input),
  quickAskSetReview: (
    input: QuickAskSetReviewInput,
  ): Promise<{ ok: boolean; result?: LiveWorkersSetReviewResult; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-set-review", input),
  getQuickAskMessages: (
    target: QuickAskTargetRef,
  ): Promise<{ ok: boolean; sessionId: string | null; messages: QuickAskMessagePreview[]; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-messages", target),
  getQuickAskPendingGates: (): Promise<{
    ok: boolean;
    gates: ShellGatePreview[];
    total: number;
    error?: string;
  }> => ipcRenderer.invoke("looper-shell:quick-ask-gates"),
  submitQuickAsk: (
    input: QuickAskSendInput | string,
    openMainAfter?: boolean,
  ): Promise<{
    ok: boolean;
    sessionId?: string | null;
    messageId?: string | null;
    correlationId?: string | null;
    error?: string;
  }> => {
    const normalized: QuickAskSendInput =
      typeof input === "string"
        ? { text: input, openMainAfter: Boolean(openMainAfter) }
        : input;
    return ipcRenderer.invoke("looper-shell:quick-ask-send", normalized);
  },
  watchQuickAskReply: (
    correlationId: string,
  ): Promise<{ ok: boolean; runId?: string; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-watch-reply", { correlationId }),
  stopQuickAskReplyWatch: (): Promise<void> =>
    ipcRenderer.invoke("looper-shell:quick-ask-stop-watch"),
  createDirectTask: (input: {
    requirement: string;
    projectId?: string | null;
    openMainAfter?: boolean;
  }): Promise<{ ok: boolean; taskId?: string; projectId?: string; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-create-task", input),
  replyQuickAskGate: (input: {
    taskId: string;
    step: string;
    text: string;
    agendaItemId?: string | null;
    option?: string | null;
  }): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke("looper-shell:quick-ask-gate-reply", input),
  listWorkItems: (input?: {
    status?: WorkItemStatus[];
    managerId?: string | null;
    projectId?: string | null;
    needsYouOnly?: boolean;
    limit?: number;
    cursor?: string | null;
  }): Promise<
    { ok: boolean; error?: string } & WorkItemListResult
  > => ipcRenderer.invoke("looper-shell:work-items-list", input ?? {}),
  getWorkItem: (input: {
    itemId: string;
    includeEvents?: boolean;
    includeLinks?: boolean;
  }): Promise<
    { ok: boolean; error?: string } & WorkItemGetResult
  > => ipcRenderer.invoke("looper-shell:work-items-get", input),
  answerWorkItem: (input: {
    itemId: string;
    answers: WorkItemAnswerInput[];
    expectedVersion?: number | null;
    nextStatus?: "in_progress" | "done" | "cancelled";
    via?: WorkItemVia;
  }): Promise<
    {
      ok: boolean;
      conflict?: boolean;
      currentVersion?: number | null;
      currentStatus?: string | null;
      error?: string;
    } & WorkItemAnswerResult
  > => ipcRenderer.invoke("looper-shell:work-items-answer", input),
  setWorkItemStatus: (input: {
    itemId: string;
    status: WorkItemStatus;
    expectedVersion?: number | null;
    wakeSourceKind?: WorkItemWakeSourceKind | null;
    wakeSourceId?: string | null;
    wakeAt?: string | null;
    wakeReason?: string;
    note?: string;
    reopen?: boolean;
  }): Promise<
    {
      ok: boolean;
      conflict?: boolean;
      currentVersion?: number | null;
      currentStatus?: string | null;
      error?: string;
    } & WorkItemMutationResult
  > => ipcRenderer.invoke("looper-shell:work-items-set-status", input),
  doneWorkItem: (input: {
    itemId: string;
    expectedVersion?: number | null;
    resolution?: string;
  }): Promise<
    {
      ok: boolean;
      conflict?: boolean;
      currentVersion?: number | null;
      currentStatus?: string | null;
      error?: string;
    } & WorkItemMutationResult
  > => ipcRenderer.invoke("looper-shell:work-items-done", input),
  cancelWorkItem: (input: {
    itemId: string;
    expectedVersion?: number | null;
    reason?: string;
  }): Promise<
    {
      ok: boolean;
      conflict?: boolean;
      currentVersion?: number | null;
      currentStatus?: string | null;
      error?: string;
    } & WorkItemMutationResult
  > => ipcRenderer.invoke("looper-shell:work-items-cancel", input),
  listAutomations: (input?: {
    kind?: AutomationKind;
    enabled?: boolean;
    managerId?: string;
    projectId?: string;
    limit?: number;
  }): Promise<
    { ok: boolean; error?: string } & AutomationListResult
  > => ipcRenderer.invoke("looper-shell:automations-list", input ?? {}),
  getAutomation: (input: {
    automationId: string;
  }): Promise<
    { ok: boolean; error?: string } & AutomationGetResult
  > => ipcRenderer.invoke("looper-shell:automations-get", input),
  registerWatchPr: (input: {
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
  }): Promise<
    { ok: boolean; error?: string } & WatchPrResult
  > => ipcRenderer.invoke("looper-shell:automations-watch-pr", input),
  getContractGatesSummary: (input?: {
    repo?: string;
    limit?: number;
  }): Promise<
    { ok: boolean; error?: string } & ContractGatesReadOnlySummary
  > => ipcRenderer.invoke("looper-shell:contract-gates-summary", input ?? {}),
  getBotCollabSummary: (input?: { limit?: number }): Promise<BotCollabSummaryResult> =>
    ipcRenderer.invoke("botCollab:summary", input ?? {}),
  getBotCollabDirectory: (input?: { query?: string }): Promise<BotDirectoryListResult> =>
    ipcRenderer.invoke("botCollab:directory", input ?? {}),
  listBotMailThreads: (input?: {
    botId?: string;
    status?: BotMailThreadStatus;
    workItemId?: string;
    limit?: number;
    cursor?: string | null;
  }): Promise<BotMailThreadsListResult> =>
    ipcRenderer.invoke("botCollab:listThreads", input ?? {}),
  getBotMailThread: (input: { threadId: string }): Promise<BotMailThreadGetResult> =>
    ipcRenderer.invoke("botCollab:getThread", input),
  sendBotMail: (input: BotMailSendInput): Promise<BotMailSendResult> =>
    ipcRenderer.invoke("botCollab:sendMail", input),
  replyBotMail: (input: BotMailReplyInput): Promise<BotMailReplyResult> =>
    ipcRenderer.invoke("botCollab:replyMail", input),
  closeBotMailThread: (input: {
    threadId: string;
    reason?: string;
  }): Promise<BotMailCloseResult> => ipcRenderer.invoke("botCollab:closeThread", input),
  listBotGroupRooms: (input?: {
    status?: BotGroupRoomStatus;
    botId?: string;
    workItemId?: string;
    limit?: number;
  }): Promise<BotRoomsListResult> => ipcRenderer.invoke("botCollab:listRooms", input ?? {}),
  getBotGroupRoom: (input: {
    roomId: string;
    limit?: number;
  }): Promise<BotRoomGetResult> => ipcRenderer.invoke("botCollab:getRoom", input),
  postBotGroupRoomMessage: (input: BotRoomPostInput): Promise<BotRoomPostResult> =>
    ipcRenderer.invoke("botCollab:postRoom", input),
  resizeQuickAsk: (height: number): Promise<void> =>
    ipcRenderer.invoke("looper-shell:quick-ask-resize", height),
  captureContextSnap: (): Promise<ContextSnapPayload> =>
    ipcRenderer.invoke("looper-shell:snap-context"),
  formatContextSnap: (
    snap: ContextSnapPayload,
    selection: ContextSnapSelection,
    locale?: ContextSnapLocale,
  ): Promise<string> =>
    ipcRenderer.invoke("looper-shell:format-context-snap", { snap, selection, locale }),
  getPathForFile: (file: File): string => {
    try {
      return webUtils.getPathForFile(file) || "";
    } catch {
      return "";
    }
  },
  closeQuickAsk: (): Promise<void> => ipcRenderer.invoke("looper-shell:close-quick-ask"),
  closePairDialog: (): Promise<void> => ipcRenderer.invoke("looper-shell:close-pair-dialog"),
  getShortcuts: (): Promise<ShellShortcutsState> => ipcRenderer.invoke("shortcuts:get"),
  setShortcuts: (input: ShellShortcutSetInput): Promise<ShellShortcutUpdateResult> =>
    ipcRenderer.invoke("shortcuts:set", input),
  resetShortcuts: (): Promise<ShellShortcutUpdateResult> => ipcRenderer.invoke("shortcuts:reset"),
  openShortcutsPopover: (anchor?: { x: number; y: number }): Promise<void> =>
    ipcRenderer.invoke("shortcuts:open-popover", anchor),
  closeShortcutsPopover: (): Promise<void> => ipcRenderer.invoke("shortcuts:close-popover"),
  onShortcutsChanged: (callback: (payload: ShellShortcutsState) => void): (() => void) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: ShellShortcutsState) => {
      callback(payload);
    };
    ipcRenderer.on("shortcuts:changed", listener);
    return () => ipcRenderer.removeListener("shortcuts:changed", listener);
  },
  onStateChanged: (callback: (payload: ShellStatePayload) => void): (() => void) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: ShellStatePayload) => {
      callback(payload);
    };
    ipcRenderer.on("looper-shell:state", listener);
    return () => ipcRenderer.removeListener("looper-shell:state", listener);
  },
  onQuickAskShown: (callback: () => void): (() => void) => {
    const listener = () => callback();
    ipcRenderer.on("looper-shell:quick-ask-shown", listener);
    return () => ipcRenderer.removeListener("looper-shell:quick-ask-shown", listener);
  },
  onQuickAskHidden: (callback: () => void): (() => void) => {
    const listener = () => callback();
    ipcRenderer.on("looper-shell:quick-ask-hidden", listener);
    return () => ipcRenderer.removeListener("looper-shell:quick-ask-hidden", listener);
  },
  onQuickAskShortcut: (
    callback: (payload: { action: "approve-gate" | "reject-gate" }) => void,
  ): (() => void) => {
    const listener = (
      _event: Electron.IpcRendererEvent,
      payload: { action: "approve-gate" | "reject-gate" },
    ) => callback(payload);
    ipcRenderer.on("looper-shell:quick-ask-shortcut", listener);
    return () => ipcRenderer.removeListener("looper-shell:quick-ask-shortcut", listener);
  },
  onRealtimeEvent: (callback: (payload: DesktopRealtimeEvent) => void): (() => void) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: DesktopRealtimeEvent) => {
      callback(payload);
    };
    ipcRenderer.on("looper-shell:realtime-event", listener);
    return () => ipcRenderer.removeListener("looper-shell:realtime-event", listener);
  },
  onQuickAskReplyEvent: (
    callback: (payload: QuickAskReplyStreamEvent) => void,
  ): (() => void) => {
    const listener = (_event: Electron.IpcRendererEvent, payload: QuickAskReplyStreamEvent) => {
      callback(payload);
    };
    ipcRenderer.on("looper-shell:quick-ask-reply-event", listener);
    return () => ipcRenderer.removeListener("looper-shell:quick-ask-reply-event", listener);
  },
});
