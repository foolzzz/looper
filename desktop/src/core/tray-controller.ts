import { type DesktopLocale, localizeServerDisplayName } from "./appearance-store";
import {
  type FleetPulseSessionItem,
  type FleetPulseSnapshot,
  type FleetPulseWorkerItem,
  type FleetWorkerTreeNode,
  buildFleetSessionTree,
  buildWorkerRouteHash,
  flattenWorkerTree,
  formatBotDisplayName,
  formatWorkerSeatLabel,
} from "./fleet-pulse";
import type { WorktreeAppId } from "./worktree-opener";
import type { WorkItem } from "./work-items";

export interface TrayGateAgendaItem {
  id?: string;
  question?: string;
  options?: string[];
  status?: string;
}

export interface RawGateListRow {
  task?: {
    task_id?: string;
    name?: string;
    status?: string;
    project_name?: string;
  };
  gate?: {
    step?: string;
    topic?: string;
    waiting_on?: string | null;
    opened_at?: string | null;
    agenda?: TrayGateAgendaItem[];
  };
}

export interface TrayGateItem {
  taskId: string;
  taskName: string;
  step: string;
  topic: string;
  question: string | null;
  options: string[];
  openedAt: string | null;
  agendaItemId: string | null;
  /** Non-null when this gate can be approved with a single clear confirmation reply. */
  quickApproveOption: string | null;
  /** Non-null when the open agenda exposes a clear reject/decline option. */
  quickRejectOption?: string | null;
}

export interface TrayRunningTaskItem {
  taskId: string;
  name: string;
  projectName?: string | null;
  status: string;
  openConcernsCount?: number;
  hasCollaborationAlert?: boolean;
}

export interface TrayLiveWorkerItem {
  dispatchId: string;
  taskId: string | null;
  managerId: string;
  botName: string;
  seatKey: string;
  state: string;
  currentActivity: string | null;
  currentActivityKind?: string | null;
  currentActivityStartedAt?: string | null;
  chatSessionId?: string | null;
  coordinatorSessionKey?: string | null;
  workDir?: string | null;
  worktreeMode?: "shared" | "worktree";
  projectId?: string | null;
  parentDispatchId?: string | null;
  treeDepth?: number;
  roleKind?: "work" | "review";
  roleKey?: string;
  title?: string;
  updatedAt?: string | null;
}

export interface TrayWorktreeAppRef {
  id: WorktreeAppId;
  label: string;
}

export interface TrayServerOption {
  id: string;
  kind: "local" | "remote";
  name: string;
  url: string;
}

export interface TrayPoolProviderSummary {
  providerId: string;
  activeCount: number;
  exhaustedCount: number;
  totalCount: number;
  highestUtilizationPct: number | null;
}

export interface TrayStatusInput {
  activeServer: TrayServerOption;
  servers: TrayServerOption[];
  reachable: boolean;
  version: string | null;
  error?: string;
  runningTasksCount: number;
  readyTasksCount: number;
  attentionTasksCount: number;
  /** Total from /api/v1/attention/summary when enabled; null when disabled or unavailable. */
  attentionTotal: number | null;
  waitingUserGates: TrayGateItem[];
  waitingUserGatesTotal: number;
  /** Pending Needs You Work Items (M1 unified ledger). */
  needsYouWorkItems?: WorkItem[];
  needsYouWorkItemsTotal?: number;
  /** Number of recently blocked code-level contract gates. */
  blockedContractGatesCount?: number;
  /** Pending cross-Bot handoff mail threads awaiting action. */
  pendingBotHandoffsCount?: number;
  /** Circuit-broken cross-Bot mail threads requiring operator intervention. */
  circuitBrokenBotMailCount?: number;
  /** Total active (open + circuit-broken) cross-Bot mail threads for menu display. */
  pendingBotMailCount?: number;
  runningTasks?: TrayRunningTaskItem[];
  /** Active Bot Sessions from Fleet Pulse (grouped recursively with activeWorkers). */
  activeSessions?: FleetPulseSessionItem[];
  /** Live active workers with real-time micro-status for the macOS Menu Bar. */
  activeWorkers?: TrayLiveWorkerItem[];
  /** True when attached to the local Looper server (enables IDE & Terminal actions). */
  isLocalServer?: boolean;
  /** Preferred installed IDE/editor app for 1-click Open in IDE actions. */
  preferredIdeApp?: TrayWorktreeAppRef | null;
  /** Preferred installed macOS terminal app for 1-click Open in Terminal actions. */
  preferredTerminalApp?: TrayWorktreeAppRef | null;
  /** Reference clock for elapsed durations (defaults to Date.now()). */
  nowMs?: number;
  /** Total open Peer Critic / consensus concerns across running tasks (optional). */
  openConsensusConcernsCount?: number;
  poolProviders?: TrayPoolProviderSummary[];
  desktopServiceRunning?: boolean;
  locale?: DesktopLocale;
  /** Active Quick Ask accelerator; undefined defaults to "Alt+Space", null omits accelerator. */
  quickAskAccelerator?: string | null;
  /** Active Workbench toggle accelerator; undefined defaults to "CommandOrControl+Shift+L", null omits accelerator. */
  workbenchAccelerator?: string | null;
}

export type TrayMenuAction =
  | { type: "open-workbench"; hash?: string }
  | { type: "open-popout"; hash: string; title?: string }
  | { type: "open-worktree-ide"; dirPath: string; appId?: WorktreeAppId }
  | {
      type: "open-worktree-terminal";
      dirPath: string;
      appId?: WorktreeAppId;
      key?: string;
      routeHash?: string;
    }
  | { type: "open-quick-ask" }
  | {
      type: "approve-gate";
      taskId: string;
      step: string;
      text: string;
      agendaItemId: string | null;
      option: string | null;
    }
  | {
      type: "reject-gate";
      taskId: string;
      step: string;
      text: string;
      agendaItemId: string | null;
      option: string | null;
    }
  | { type: "open-gate"; taskId: string; step: string; hash: string }
  | {
      type: "answer-work-item";
      itemId: string;
      askId: string;
      selectedKey: string;
      expectedVersion: number;
    }
  | { type: "stop-task"; taskId: string }
  | { type: "switch-server"; serverId: string }
  | { type: "open-pair-dialog" }
  | { type: "service-action"; action: "start" | "restart" }
  | { type: "open-serve-log" }
  | { type: "toggle-desktop-service" }
  | { type: "refresh-desktop-service" }
  | { type: "set-locale"; locale: DesktopLocale }
  | { type: "check-updates" }
  | { type: "quit" };

export interface TrayMenuNode {
  type?: "normal" | "separator" | "radio";
  label?: string;
  enabled?: boolean;
  checked?: boolean;
  accelerator?: string;
  action?: TrayMenuAction;
  submenu?: TrayMenuNode[];
}

export interface TrayPresentation {
  needsYouCount: number;
  hasAttention: boolean;
  iconVariant: "normal" | "attention";
  /** Text rendered beside the macOS Menu Bar icon (empty string when quiet). */
  title: string;
  tooltip: string;
  items: TrayMenuNode[];
}

const SIMPLE_APPROVE_PATTERN =
  /^(approve|approved|confirm|confirmed|yes|ok|okay|proceed|accept|allow|continue|lgtm|批准|同意|确认|通过|允许|继续)\b/i;

const SIMPLE_REJECT_PATTERN =
  /^(reject|rejected|decline|declined|deny|denied|no|cancel|cancelled|hold|stop|abort|驳回|拒绝|不同意|取消|中止|暂缓)\b/i;

const MAX_TRAY_RUNNING_TASKS = 8;
const MAX_TRAY_LIVE_WORKERS = 6;
const MAX_TRAY_BOT_SESSIONS = 6;

function formatElapsedShort(startedAtIso: string | null | undefined, nowMs: number): string {
  if (!startedAtIso) return "";
  const parsed = Date.parse(startedAtIso);
  if (!Number.isFinite(parsed)) return "";
  const sec = Math.max(0, Math.floor((nowMs - parsed) / 1000));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m`;
  return `${Math.floor(min / 60)}h`;
}

function activityKindGlyph(kind: string | null | undefined): string {
  switch (kind) {
    case "tool":
      return "⚙ ";
    case "thinking":
      return "◌ ";
    case "assistant":
      return "✎ ";
    case "room":
      return "⇄ ";
    default:
      return "";
  }
}

function buildIdeWorkspaceActions(params: {
  dirPath: string | null;
  isLocalServer: boolean;
  preferredIdeApp: TrayWorktreeAppRef | null;
  preferredTerminalApp: TrayWorktreeAppRef | null;
  terminalKey: string;
  routeHash: string;
  tx: (zh: string, en: string) => string;
}): TrayMenuNode[] {
  if (!params.isLocalServer || !params.dirPath) return [];
  const actions: TrayMenuNode[] = [{ type: "separator" }];
  const ideLabel = params.preferredIdeApp?.label || "IDE";
  actions.push({
    label: params.tx(`在 ${ideLabel} 中打开`, `Open in ${ideLabel}`),
    action: {
      type: "open-worktree-ide",
      dirPath: params.dirPath,
      appId: params.preferredIdeApp?.id,
    },
  });
  const termLabel = params.preferredTerminalApp?.label || params.tx("终端", "Terminal");
  actions.push({
    label: params.tx(`在 ${termLabel} 中打开终端`, `Open Terminal (${termLabel})`),
    action: {
      type: "open-worktree-terminal",
      dirPath: params.dirPath,
      appId: params.preferredTerminalApp?.id,
      key: params.terminalKey,
      routeHash: params.routeHash,
    },
  });
  return actions;
}

function toFleetWorkerItem(worker: TrayLiveWorkerItem): FleetPulseWorkerItem {
  const validState =
    worker.state === "starting" ||
    worker.state === "working" ||
    worker.state === "idle" ||
    worker.state === "stopping" ||
    worker.state === "released" ||
    worker.state === "failed"
      ? worker.state
      : "working";
  const validKind =
    worker.currentActivityKind === "tool" ||
    worker.currentActivityKind === "thinking" ||
    worker.currentActivityKind === "assistant" ||
    worker.currentActivityKind === "room" ||
    worker.currentActivityKind === "idle"
      ? worker.currentActivityKind
      : null;
  return {
    dispatchId: worker.dispatchId,
    taskId: worker.taskId,
    managerId: worker.managerId,
    botName: worker.botName,
    coordinatorSessionKey: worker.coordinatorSessionKey ?? null,
    chatSessionId: worker.chatSessionId ?? null,
    seatKey: worker.seatKey,
    roleKind: worker.roleKind === "review" ? "review" : "work",
    roleKey: worker.roleKey || "worker",
    title: worker.title || worker.seatKey,
    state: validState,
    workDir: worker.workDir || "",
    worktreeMode: worker.worktreeMode === "worktree" ? "worktree" : "shared",
    projectId: worker.projectId ?? null,
    parentDispatchId: worker.parentDispatchId ?? null,
    treeDepth: typeof worker.treeDepth === "number" ? worker.treeDepth : 1,
    currentActivity: worker.currentActivity,
    currentActivityKind: validKind,
    currentActivityStartedAt: worker.currentActivityStartedAt ?? null,
    updatedAt: worker.updatedAt ?? null,
  };
}

function buildWorkerSubmenu(params: {
  worker: FleetPulseWorkerItem;
  resolvedWorkDir: string | null;
  locale: DesktopLocale;
  isLocalServer: boolean;
  preferredIdeApp: TrayWorktreeAppRef | null;
  preferredTerminalApp: TrayWorktreeAppRef | null;
  tx: (zh: string, en: string) => string;
}): TrayMenuNode[] {
  const workerHash = buildWorkerRouteHash(params.worker);
  const botLabel = formatBotDisplayName(params.worker.managerId, params.worker.botName, params.locale);
  const seatLabel = formatWorkerSeatLabel(params.worker.seatKey);
  return [
    {
      label: params.tx("打开 Worker 对话", "Open Worker"),
      action: { type: "open-workbench", hash: workerHash },
    },
    {
      label: params.tx("独立窗口", "Open Popout Window"),
      action: {
        type: "open-popout",
        hash: workerHash,
        title: `${botLabel} › ${seatLabel}`,
      },
    },
    ...buildIdeWorkspaceActions({
      dirPath: params.resolvedWorkDir,
      isLocalServer: params.isLocalServer,
      preferredIdeApp: params.preferredIdeApp,
      preferredTerminalApp: params.preferredTerminalApp,
      terminalKey: `worker:${params.worker.dispatchId}`,
      routeHash: workerHash,
      tx: params.tx,
    }),
  ];
}

function formatWorkerLineLabel(params: {
  node: FleetWorkerTreeNode;
  depth: number;
  nowMs: number;
  includeBotName: boolean;
  locale: DesktopLocale;
  tx: (zh: string, en: string) => string;
}): string {
  const { worker } = params.node;
  const isWorking = worker.state === "working" || worker.state === "starting";
  const elapsed = isWorking ? formatElapsedShort(worker.currentActivityStartedAt, params.nowMs) : "";
  const glyph = isWorking ? activityKindGlyph(worker.currentActivityKind) : "";
  const activityText = worker.currentActivity?.trim()
    ? `${glyph}${worker.currentActivity.trim()}`
    : isWorking
      ? params.tx("执行中", "working")
      : params.tx("待命", "idle");
  const elapsedPart = elapsed ? ` (${elapsed})` : "";
  const seatLabel = formatWorkerSeatLabel(worker.seatKey);
  if (params.includeBotName) {
    const botLabel = formatBotDisplayName(worker.managerId, worker.botName, params.locale);
    return truncateLabel(`⚡ ${botLabel} › ${seatLabel}: ${activityText}${elapsedPart}`, 68);
  }
  const indent = params.depth > 1 ? `${"  ".repeat(Math.min(3, params.depth - 1))}└─ ` : "↳ ";
  return truncateLabel(`${indent}${seatLabel}: ${activityText}${elapsedPart}`, 68);
}

function truncateLabel(text: string, maxLength: number): string {
  const compact = text.replace(/\s+/g, " ").trim();
  if (compact.length <= maxLength) {
    return compact;
  }
  return `${compact.slice(0, Math.max(1, maxLength - 1)).trimEnd()}…`;
}

/**
 * Determine whether a gate's open agenda can safely be answered with a 1-click Approve action.
 */
export function findSimpleApproveOption(
  agenda: TrayGateAgendaItem[] | null | undefined,
): { agendaItemId: string | null; option: string | null } {
  const items = Array.isArray(agenda) ? agenda : [];
  const openItems = items.filter((item) => item && item.status === "open");

  if (openItems.length === 0) {
    return { agendaItemId: null, option: "Approved" };
  }
  if (openItems.length > 1) {
    return {
      agendaItemId: typeof openItems[0].id === "string" ? openItems[0].id : null,
      option: null,
    };
  }

  const single = openItems[0];
  const agendaItemId = typeof single.id === "string" && single.id.trim() ? single.id.trim() : null;
  const options = Array.isArray(single.options)
    ? single.options.filter((opt): opt is string => typeof opt === "string" && opt.trim().length > 0)
    : [];

  if (options.length === 0) {
    return { agendaItemId, option: null };
  }
  if (options.length === 1) {
    return { agendaItemId, option: options[0].trim() };
  }
  const matching = options.find((opt) => SIMPLE_APPROVE_PATTERN.test(opt.trim()));
  if (matching) {
    return { agendaItemId, option: matching.trim() };
  }
  return { agendaItemId, option: null };
}

/**
 * Determine whether a gate's open agenda exposes an explicit single-question Reject/Decline option.
 */
export function findSimpleRejectOption(
  agenda: TrayGateAgendaItem[] | null | undefined,
): { agendaItemId: string | null; option: string | null } {
  const items = Array.isArray(agenda) ? agenda : [];
  const openItems = items.filter((item) => item && item.status === "open");
  if (openItems.length !== 1) {
    return { agendaItemId: null, option: null };
  }
  const single = openItems[0];
  const agendaItemId = typeof single.id === "string" && single.id.trim() ? single.id.trim() : null;
  const options = Array.isArray(single.options)
    ? single.options.filter((opt): opt is string => typeof opt === "string" && opt.trim().length > 0)
    : [];
  const matching = options.find((opt) => SIMPLE_REJECT_PATTERN.test(opt.trim()));
  if (matching) {
    return { agendaItemId, option: matching.trim() };
  }
  return { agendaItemId, option: null };
}

export function extractTrayGateItem(row: RawGateListRow): TrayGateItem | null {
  const taskId = typeof row.task?.task_id === "string" ? row.task.task_id.trim() : "";
  const step = typeof row.gate?.step === "string" ? row.gate.step.trim() : "";
  if (!taskId || !step) {
    return null;
  }
  const taskName =
    typeof row.task?.name === "string" && row.task.name.trim() ? row.task.name.trim() : taskId;
  const topic =
    typeof row.gate?.topic === "string" && row.gate.topic.trim() ? row.gate.topic.trim() : step;
  const agenda = Array.isArray(row.gate?.agenda) ? row.gate!.agenda : [];
  const firstOpen = agenda.find((item) => item && item.status === "open");
  const question =
    typeof firstOpen?.question === "string" && firstOpen.question.trim()
      ? firstOpen.question.trim()
      : null;
  const options = Array.isArray(firstOpen?.options)
    ? firstOpen!.options.filter((opt): opt is string => typeof opt === "string" && opt.trim().length > 0)
    : [];
  const approve = findSimpleApproveOption(agenda);
  const reject = findSimpleRejectOption(agenda);

  return {
    taskId,
    taskName,
    step,
    topic,
    question,
    options,
    openedAt: typeof row.gate?.opened_at === "string" ? row.gate.opened_at : null,
    agendaItemId: approve.agendaItemId,
    quickApproveOption: approve.option,
    quickRejectOption: reject.option,
  };
}

export function computeNeedsYouCount(input: Pick<
  TrayStatusInput,
  | "reachable"
  | "attentionTotal"
  | "waitingUserGatesTotal"
  | "attentionTasksCount"
  | "needsYouWorkItemsTotal"
  | "blockedContractGatesCount"
  | "pendingBotHandoffsCount"
  | "circuitBrokenBotMailCount"
>): number {
  if (!input.reachable) {
    return 0;
  }
  const waitingGates = Math.max(0, Math.round(input.waitingUserGatesTotal || 0));
  const workItemsCount = Math.max(0, Math.round(input.needsYouWorkItemsTotal || 0));
  const blockedGatesCount = Math.max(0, Math.round(input.blockedContractGatesCount || 0));
  const pendingHandoffs = Math.max(0, Math.round(input.pendingBotHandoffsCount || 0));
  const circuitBrokenMail = Math.max(0, Math.round(input.circuitBrokenBotMailCount || 0));
  const baseCount =
    typeof input.attentionTotal === "number" && Number.isFinite(input.attentionTotal)
      ? Math.max(0, Math.round(input.attentionTotal), waitingGates, workItemsCount)
      : Math.max(waitingGates, workItemsCount, Math.max(0, Math.round(input.attentionTasksCount || 0)));
  return baseCount + blockedGatesCount + pendingHandoffs + circuitBrokenMail;
}

/**
 * Pure presentation builder for the macOS Menu Bar Tray icon, title, tooltip and menu tree.
 */
export function buildTrayPresentation(input: TrayStatusInput): TrayPresentation {
  const locale: DesktopLocale = input.locale === "zh" ? "zh" : "en";
  const isZh = locale === "zh";
  const tx = (zh: string, en: string) => (isZh ? zh : en);

  const needsYouCount = computeNeedsYouCount(input);
  const hasAttention = input.reachable && needsYouCount > 0;
  const iconVariant: "normal" | "attention" = hasAttention ? "attention" : "normal";
  const title = hasAttention ? ` ${needsYouCount}` : "";

  const activeServerLabel = localizeServerDisplayName(input.activeServer.name, locale);
  const statusLine = input.reachable
    ? tx(
        `运行中: ${input.runningTasksCount} · 待处理: ${needsYouCount} · 就绪: ${input.readyTasksCount}`,
        `Running: ${input.runningTasksCount} · Needs You: ${needsYouCount} · Ready: ${input.readyTasksCount}`,
      )
    : tx(
        `已离线（${input.error || "无法连接"}）`,
        `Offline (${input.error || "unreachable"})`,
      );

  const topGates = input.waitingUserGates.slice(0, 3);
  const gatesTotal = Math.max(input.waitingUserGatesTotal, topGates.length);

  const quickAskAccel =
    input.quickAskAccelerator === undefined ? "Alt+Space" : input.quickAskAccelerator;
  const workbenchAccel =
    input.workbenchAccelerator === undefined
      ? quickAskAccel === "CommandOrControl+Shift+L"
        ? null
        : "CommandOrControl+Shift+L"
      : input.workbenchAccelerator;

  const items: TrayMenuNode[] = [
    {
      label: `${activeServerLabel}${input.version ? ` (v${input.version})` : ""}`,
      enabled: false,
    },
    { label: statusLine, enabled: false },
    { type: "separator" },
    {
      label: tx("快速提问…", "Quick Ask…"),
      ...(quickAskAccel ? { accelerator: quickAskAccel } : {}),
      action: { type: "open-quick-ask" },
    },
    {
      label: tx("打开工作台", "Open Workbench"),
      ...(workbenchAccel ? { accelerator: workbenchAccel } : {}),
      action: { type: "open-workbench" },
    },
    {
      label: tx("任务进度看板", "Task Progress Board"),
      accelerator: "CommandOrControl+Shift+B",
      action: { type: "open-workbench", hash: "#tasks?view=board" },
    },
  ];

  const pendingBotMail = Math.max(0, Math.round(input.pendingBotMailCount || 0));
  const circuitBrokenMail = Math.max(0, Math.round(input.circuitBrokenBotMailCount || 0));
  if (input.reachable && (pendingBotMail > 0 || circuitBrokenMail > 0)) {
    const mailLabel =
      circuitBrokenMail > 0
        ? tx(
            `跨 Bot 邮件: ${pendingBotMail} 待处理（${circuitBrokenMail} 熔断）`,
            `Bot Mail: ${pendingBotMail} pending (${circuitBrokenMail} circuit-broken)`,
          )
        : tx(
            `跨 Bot 邮件: ${pendingBotMail} 待处理`,
            `Bot Mail: ${pendingBotMail} pending`,
          );
    items.push({
      label: mailLabel,
      action: { type: "open-workbench", hash: "#work?tab=bot_mail" },
    });
  }

  // Actionable Pending Gates section
  items.push({ type: "separator" });
  if (input.reachable && topGates.length > 0) {
    items.push({
      label: tx(`待确认门禁 (${gatesTotal})`, `Pending Gates (${gatesTotal})`),
      enabled: false,
    });
    for (const gate of topGates) {
      const gateHash = `#tasks/${encodeURIComponent(gate.taskId)}`;
      const submenu: TrayMenuNode[] = [];
      if (gate.question) {
        submenu.push({ label: truncateLabel(gate.question, 64), enabled: false });
        submenu.push({ type: "separator" });
      }
      if (gate.quickApproveOption) {
        const optLabel = truncateLabel(gate.quickApproveOption, 28);
        submenu.push({
          label: tx(`批准 (${optLabel})`, `Approve (${optLabel})`),
          action: {
            type: "approve-gate",
            taskId: gate.taskId,
            step: gate.step,
            text: gate.quickApproveOption,
            agendaItemId: gate.agendaItemId,
            option: gate.agendaItemId ? gate.quickApproveOption : null,
          },
        });
      }
      const rejectOption =
        typeof gate.quickRejectOption === "string" && gate.quickRejectOption.trim()
          ? gate.quickRejectOption.trim()
          : null;
      const rejectFallbackText = tx("已从桌面菜单栏驳回", "Rejected from Desktop Tray");
      submenu.push({
        label: rejectOption
          ? tx(`驳回 (${truncateLabel(rejectOption, 28)})`, `Reject (${truncateLabel(rejectOption, 28)})`)
          : tx("驳回", "Reject"),
        action: {
          type: "reject-gate",
          taskId: gate.taskId,
          step: gate.step,
          text: rejectOption ?? rejectFallbackText,
          agendaItemId: rejectOption ? gate.agendaItemId : null,
          option: rejectOption && gate.agendaItemId ? rejectOption : null,
        },
      });
      submenu.push({
        label: tx("打开详情", "Open Gate"),
        action: {
          type: "open-gate",
          taskId: gate.taskId,
          step: gate.step,
          hash: gateHash,
        },
      });
      submenu.push({
        label: tx("查看 LLM Trace", "Inspect LLM Trace"),
        action: {
          type: "open-workbench",
          hash: `${gateHash}?inspector=trace`,
        },
      });
      items.push({
        label: truncateLabel(`${gate.taskName}: ${gate.topic}`, 52),
        submenu,
      });
    }
    items.push({
      label: tx("查看全部门禁…", "View All Gates…"),
      action: { type: "open-workbench", hash: "#gates" },
    });
  } else {
    items.push({
      label: input.reachable
        ? tx("待确认门禁: 0", "Pending Gates: 0")
        : tx("待确认门禁: 不可用", "Pending Gates: unavailable"),
      enabled: false,
    });
  }

  // Actionable Needs You Work Items section (M1)
  const topWorkItems =
    input.reachable && Array.isArray(input.needsYouWorkItems)
      ? input.needsYouWorkItems.slice(0, 4)
      : [];
  const workItemsTotal = Math.max(
    Math.max(0, Math.round(input.needsYouWorkItemsTotal || 0)),
    topWorkItems.length,
  );
  if (input.reachable && topWorkItems.length > 0) {
    items.push({ type: "separator" });
    items.push({
      label: tx(`待你拍板 (${workItemsTotal})`, `Needs You (${workItemsTotal})`),
      enabled: false,
    });
    for (const wi of topWorkItems) {
      const firstAsk = wi.asks[0];
      const submenu: TrayMenuNode[] = [];
      if (firstAsk?.question) {
        submenu.push({ label: truncateLabel(firstAsk.question, 64), enabled: false });
        submenu.push({ type: "separator" });
      }
      if (firstAsk && wi.asks.length === 1 && !firstAsk.multiSelect && firstAsk.options.length > 0) {
        for (let idx = 0; idx < firstAsk.options.slice(0, 4).length; idx++) {
          const opt = firstAsk.options[idx];
          const isRec = firstAsk.recommendedIndex === idx;
          const labelPrefix = isRec ? "★ " : "";
          submenu.push({
            label: truncateLabel(`${labelPrefix}${opt.label}`, 40),
            action: {
              type: "answer-work-item",
              itemId: wi.itemId,
              askId: firstAsk.id,
              selectedKey: opt.key,
              expectedVersion: wi.version,
            },
          });
        }
        submenu.push({ type: "separator" });
      }
      submenu.push({
        label: tx("在快速提问中处理…", "Handle in Quick Ask…"),
        action: { type: "open-quick-ask" },
      });
      submenu.push({
        label: tx("在工作台打开", "Open in Workbench"),
        action: {
          type: "open-workbench",
          hash: `#work?work_item=${encodeURIComponent(wi.itemId)}`,
        },
      });
      items.push({
        label: truncateLabel(`▲ ${wi.title}`, 52),
        submenu,
      });
    }
  }

  const blockedContractGatesCount = input.reachable
    ? Math.max(0, Math.round(input.blockedContractGatesCount || 0))
    : 0;
  if (blockedContractGatesCount > 0) {
    items.push({
      label: tx(
        `⛔ 契约门禁拦截: ${blockedContractGatesCount}`,
        `⛔ Blocked Contract Gates: ${blockedContractGatesCount}`,
      ),
      action: { type: "open-workbench", hash: "#work" },
    });
  }

  // Active Bot Sessions & Recursive Worker Tree section (from Fleet Pulse)
  const rawSessions =
    input.reachable && Array.isArray(input.activeSessions) ? input.activeSessions : [];
  const rawWorkers =
    input.reachable && Array.isArray(input.activeWorkers) ? input.activeWorkers : [];
  const isLocalServer = input.isLocalServer ?? input.activeServer.kind === "local";
  const preferredIdeApp = input.preferredIdeApp ?? null;
  const preferredTerminalApp = input.preferredTerminalApp ?? null;

  if (rawSessions.length > 0 || rawWorkers.length > 0) {
    const nowMs = typeof input.nowMs === "number" ? input.nowMs : Date.now();
    const fleetWorkers = rawWorkers.map(toFleetWorkerItem);
    const workingWorkersCount = fleetWorkers.filter(
      (w) => w.state === "working" || w.state === "starting",
    ).length;

    items.push({ type: "separator" });
    if (rawSessions.length > 0) {
      const fleetSnap: FleetPulseSnapshot = {
        serverTime: new Date(nowMs).toISOString(),
        reachable: true,
        summary: {
          workingSessions: rawSessions.filter((s) => s.runtimeState === "working").length,
          activeWorkers: fleetWorkers.length,
          needsYouSessions: rawSessions.filter((s) => s.runtimeState === "needs_you").length,
          waitingGates: input.waitingUserGatesTotal,
        },
        activeSessions: rawSessions,
        activeWorkers: fleetWorkers,
      };
      const groups = buildFleetSessionTree(fleetSnap).slice(0, MAX_TRAY_BOT_SESSIONS);
      items.push({
        label: tx(
          `Bot 会话与 Worker (${rawSessions.length} 会话 · ${workingWorkersCount}/${fleetWorkers.length} 活跃)`,
          `Bot Sessions & Workers (${rawSessions.length} sessions · ${workingWorkersCount}/${fleetWorkers.length} live)`,
        ),
        enabled: false,
      });

      for (const group of groups) {
        const botLabel = formatBotDisplayName(group.botId, group.botName, locale);
        const stateGlyph =
          group.runtimeState === "needs_you"
            ? "▲"
            : group.runtimeState === "working"
              ? "●"
              : "○";
        const projectTag = group.projectName ? ` [${group.projectName}]` : "";
        const workerCountTag =
          group.totalWorkers > 0
            ? ` · ⚡${group.workingWorkers}/${group.totalWorkers}`
            : "";
        const groupLabel = truncateLabel(
          `${stateGlyph} ${botLabel} · ${group.title}${projectTag}${workerCountTag}`,
          66,
        );

        const submenu: TrayMenuNode[] = [
          {
            label: tx("打开会话", "Open Session"),
            action: { type: "open-workbench", hash: group.routeHash },
          },
          {
            label: tx("独立窗口", "Open Popout Window"),
            action: {
              type: "open-popout",
              hash: group.routeHash,
              title: `${botLabel} · ${group.title}`,
            },
          },
          ...buildIdeWorkspaceActions({
            dirPath: group.resolvedWorkDir,
            isLocalServer,
            preferredIdeApp,
            preferredTerminalApp,
            terminalKey: `session:${group.groupKey}`,
            routeHash: group.routeHash,
            tx,
          }),
        ];

        const flatWorkers = flattenWorkerTree(group.workers).slice(0, MAX_TRAY_LIVE_WORKERS);
        if (flatWorkers.length > 0) {
          submenu.push({ type: "separator" });
          submenu.push({
            label: tx(`子 Worker (${flatWorkers.length})`, `Workers (${flatWorkers.length})`),
            enabled: false,
          });
          for (const { node, depth } of flatWorkers) {
            submenu.push({
              label: formatWorkerLineLabel({
                node,
                depth,
                nowMs,
                includeBotName: false,
                locale,
                tx,
              }),
              submenu: buildWorkerSubmenu({
                worker: node.worker,
                resolvedWorkDir: node.resolvedWorkDir,
                locale,
                isLocalServer,
                preferredIdeApp,
                preferredTerminalApp,
                tx,
              }),
            });
          }
        }

        items.push({
          label: groupLabel,
          submenu,
        });
      }
    } else {
      const liveWorkers = fleetWorkers.slice(0, MAX_TRAY_LIVE_WORKERS);
      items.push({
        label: tx(
          `活跃 Worker (${workingWorkersCount}/${fleetWorkers.length})`,
          `Live Workers (${workingWorkersCount}/${fleetWorkers.length})`,
        ),
        enabled: false,
      });
      for (const worker of liveWorkers) {
        const node: FleetWorkerTreeNode = {
          worker,
          depth: worker.treeDepth,
          children: [],
          resolvedWorkDir: worker.workDir || null,
        };
        items.push({
          label: formatWorkerLineLabel({
            node,
            depth: worker.treeDepth,
            nowMs,
            includeBotName: true,
            locale,
            tx,
          }),
          submenu: buildWorkerSubmenu({
            worker,
            resolvedWorkDir: node.resolvedWorkDir,
            locale,
            isLocalServer,
            preferredIdeApp,
            preferredTerminalApp,
            tx,
          }),
        });
      }
    }
  }

  // Active Running Tasks submenu (up to 8 tasks) or flat count indicator when empty
  const activeRunningTasks = input.reachable && Array.isArray(input.runningTasks)
    ? input.runningTasks.slice(0, MAX_TRAY_RUNNING_TASKS)
    : [];
  const taskDerivedConcerns = activeRunningTasks.reduce(
    (acc, task) => acc + Math.max(0, Math.floor(task.openConcernsCount ?? 0)),
    0,
  );
  const openConsensusConcerns = input.reachable
    ? Math.max(Math.max(0, Math.floor(input.openConsensusConcernsCount ?? 0)), taskDerivedConcerns)
    : 0;
  if (openConsensusConcerns > 0) {
    items.push({
      label: tx(
        `⚠ 同行质询待收敛: ${openConsensusConcerns}`,
        `⚠ Open Peer Concerns: ${openConsensusConcerns}`,
      ),
      action: { type: "open-workbench", hash: "#work" },
    });
  }
  const runningDisplayCount = input.reachable
    ? Math.max(input.runningTasksCount, activeRunningTasks.length)
    : 0;
  if (activeRunningTasks.length > 0) {
    const runningSubmenu: TrayMenuNode[] = activeRunningTasks.map((task) => {
      const taskHash = `#work/task/${encodeURIComponent(task.taskId)}`;
      const projectPrefix = task.projectName?.trim() ? `[${task.projectName.trim()}] ` : "";
      const statusSuffix = task.status?.trim() ? ` · ${task.status.trim()}` : "";
      const concernCount = Math.max(0, Math.floor(task.openConcernsCount ?? 0));
      const alertSuffix =
        concernCount > 0
          ? tx(` · ⚠ ${concernCount} 质询`, ` · ⚠ ${concernCount} concern${concernCount === 1 ? "" : "s"}`)
          : task.hasCollaborationAlert
            ? tx(" · ⚠ 协作告警", " · ⚠ Alert")
            : "";
      const taskSubmenu: TrayMenuNode[] = [
        {
          label: tx("在工作台打开", "Open in Workbench"),
          action: { type: "open-workbench", hash: taskHash },
        },
        {
          label: tx("停止任务", "Stop Task"),
          action: { type: "stop-task", taskId: task.taskId },
        },
      ];
      return {
        label: truncateLabel(`${projectPrefix}${task.name}${statusSuffix}${alertSuffix}`, 56),
        submenu: taskSubmenu,
      };
    });
    runningSubmenu.push(
      { type: "separator" },
      {
        label: tx("打开全部运行中任务…", "View All Running Tasks…"),
        action: { type: "open-workbench", hash: "#work" },
      },
    );
    items.push({
      label: tx(`运行中任务 (${runningDisplayCount})`, `Running Tasks (${runningDisplayCount})`),
      submenu: runningSubmenu,
    });
  } else {
    items.push({
      label: tx(
        `运行中任务: ${runningDisplayCount}`,
        `Running Tasks: ${runningDisplayCount}`,
      ),
      enabled: input.reachable,
      action: { type: "open-workbench", hash: "#work" },
    });
  }

  // Provider Account Pools (if available)
  const poolProviders = input.poolProviders ?? [];
  if (poolProviders.length > 0) {
    items.push({ type: "separator" });
    items.push({ label: tx("账号池状态", "Provider Account Pools"), enabled: false });
    for (const provider of poolProviders) {
      const pct =
        provider.highestUtilizationPct !== null
          ? tx(` · 最高 ${provider.highestUtilizationPct}%`, ` · max ${provider.highestUtilizationPct}%`)
          : "";
      const cool =
        provider.exhaustedCount > 0
          ? tx(`（${provider.exhaustedCount} 冷却中）`, ` (${provider.exhaustedCount} cooling)`)
          : "";
      items.push({
        label: tx(
          `  ${provider.providerId}: ${provider.activeCount}/${provider.totalCount} 可用${pct}${cool}`,
          `  ${provider.providerId}: ${provider.activeCount}/${provider.totalCount} active${pct}${cool}`,
        ),
        enabled: false,
      });
    }
  }

  // Server Switcher
  items.push({ type: "separator" });
  items.push({
    label: tx("切换服务器", "Switch Server"),
    submenu: [
      ...input.servers.map<TrayMenuNode>((srv) => ({
        label: `${localizeServerDisplayName(srv.name, locale)} (${srv.url})`,
        type: "radio",
        checked: srv.id === input.activeServer.id,
        action: { type: "switch-server", serverId: srv.id },
      })),
      { type: "separator" },
      {
        label: tx("+ 添加 / 配对远程服务器…", "+ Add / Pair Remote Server…"),
        action: { type: "open-pair-dialog" },
      },
    ],
  });

  // Local Service controls
  const dsRunning = Boolean(input.desktopServiceRunning);
  items.push({
    label: tx("本地服务控制", "Local Service"),
    submenu: [
      {
        label: tx("启动本地 Looper 服务", "Start Local Looper Service"),
        action: { type: "service-action", action: "start" },
      },
      {
        label: tx("重启本地 Looper 服务", "Restart Local Looper Service"),
        action: { type: "service-action", action: "restart" },
      },
      {
        label: tx("打开 serve.log", "Open serve.log"),
        action: { type: "open-serve-log" },
      },
      { type: "separator" },
      {
        label: tx(
          `桌面控制服务：${dsRunning ? "运行中" : "已停止"}`,
          `Desktop Control Service: ${dsRunning ? "Running" : "Stopped"}`,
        ),
        submenu: [
          {
            label: dsRunning
              ? tx("停止桌面控制服务", "Stop Desktop Control Service")
              : tx("启动桌面控制服务", "Start Desktop Control Service"),
            action: { type: "toggle-desktop-service" },
          },
          {
            label: tx("刷新桌面服务状态", "Refresh Desktop Service Status"),
            action: { type: "refresh-desktop-service" },
          },
        ],
      },
    ],
  });

  // Language switcher
  items.push({
    label: "语言 / Language",
    submenu: [
      {
        label: "中文 (简体)",
        type: "radio",
        checked: locale === "zh",
        action: { type: "set-locale", locale: "zh" },
      },
      {
        label: "English",
        type: "radio",
        checked: locale === "en",
        action: { type: "set-locale", locale: "en" },
      },
    ],
  });

  items.push({ type: "separator" });
  items.push({
    label: tx("检查更新…", "Check for Updates…"),
    action: { type: "check-updates" },
  });
  items.push({ type: "separator" });
  items.push({
    label: tx("退出 Looper", "Quit Looper"),
    accelerator: "CommandOrControl+Q",
    action: { type: "quit" },
  });

  return {
    needsYouCount,
    hasAttention,
    iconVariant,
    title,
    tooltip: `Looper (${activeServerLabel}) — ${statusLine}`,
    items,
  };
}
