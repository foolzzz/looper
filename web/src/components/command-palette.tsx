import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKey } from "react";
import {
  Activity,
  BookOpen,
  Bot,
  CalendarClock,
  ClipboardList,
  Columns2,
  Compass,
  FileCode2,
  FolderInput,
  GitBranch,
  KeyRound,
  Languages,
  LayoutDashboard,
  LayoutGrid,
  Layers,
  ListChecks,
  ListTodo,
  MessageCircleQuestion,
  MessageSquare,
  Moon,
  Monitor,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  Sliders,
  Sun,
  Terminal,
  Zap,
} from "lucide-react";
import type { Page } from "@/components/sidebar";
import {
  channelBadgeLabel,
  createNewAgentSession,
  fetchManagerRoster,
  fetchUnifiedManagerSessions,
  type ManagerRosterItem,
  type UnifiedManagerSession,
} from "@/components/work-agent-sessions";
import { formatEmployeeDisplayName } from "@/components/digital-employee-roster-pane";
import {
  clearPoolCooldown,
  fetchProviderPoolAccounts,
  pollPoolUsage,
  type ProviderPoolAccount,
} from "@/lib/api";
import {
  listPlaybooks,
  type DigitalEmployeePlaybook,
} from "@/lib/api-digital-employees";
import {
  searchLlmTraces,
  type LlmTraceSearchItem,
} from "@/lib/api-llm-traces";
import { dispatchOpenImportSession } from "@/lib/api-session-import";
import { applyLocale, useWorkLocale, type Locale } from "@/lib/i18n";
import { SETTINGS_PAGES, type SettingsPageId } from "@/lib/settings-pages";
import { useThemePreference, type ThemePreference } from "@/lib/theme";
import { useWaitingGates } from "@/lib/use-waiting-gates";
import { taskTitle, tasksSelect, workManagerSub, workStatusLabel, type SelectCandidate } from "@/lib/work";
import {
  WORKBENCH_FOCUS_PANE_EVENT,
  WORKBENCH_JUMP_DIFF_EVENT,
} from "@/components/workbench-four-pane-shell";
import { loadWorkspaceTabsState } from "@/lib/workspace-tabs-store";
import { cn } from "@/lib/utils";

export const OPEN_COMMAND_PALETTE_EVENT = "looper:open-command-palette";
export const WORKBENCH_OPEN_DIFF_FILE_EVENT = "looper:open-diff-file";

export interface WorkbenchPaletteContext {
  worktreeKey?: string | null;
  branch?: string | null;
  changedFiles?: string[];
}

let activeWorkbenchPaletteContext: WorkbenchPaletteContext = {};

export function setWorkbenchPaletteContext(ctx: WorkbenchPaletteContext): void {
  activeWorkbenchPaletteContext = {
    worktreeKey: ctx.worktreeKey ?? null,
    branch: ctx.branch ?? null,
    changedFiles: Array.isArray(ctx.changedFiles) ? ctx.changedFiles.slice(0, 100) : [],
  };
}

export function clearWorkbenchPaletteContext(): void {
  activeWorkbenchPaletteContext = {};
}

type PaletteGroupId =
  | "gates"
  | "actions"
  | "worktrees"
  | "files"
  | "agents"
  | "sessions"
  | "pool"
  | "playbooks"
  | "tasks"
  | "traces"
  | "navigation"
  | "theme";

type BadgeTone = "default" | "warning" | "danger";

interface PaletteItem {
  id: string;
  groupId: PaletteGroupId;
  group: string;
  title: string;
  subtitle?: string;
  badge?: string;
  badgeTone?: BadgeTone;
  keywords: string;
  icon: React.ElementType;
  run: () => void | Promise<void>;
}

const DEBOUNCE_MS = 160;
const EMPTY_QUERY_TOTAL_CAP = 60;
const EMPTY_QUERY_DYNAMIC_GROUP_CAP = 6;
export const COMMAND_PALETTE_CACHE_TTL_MS = 30_000;

export interface CommandPaletteSessionEntry {
  managerId: string;
  managerName: string;
  session: UnifiedManagerSession;
}

interface CommandPaletteIndexCache {
  managers: ManagerRosterItem[];
  sessions: CommandPaletteSessionEntry[];
  poolAccounts: ProviderPoolAccount[];
  playbooks: DigitalEmployeePlaybook[];
  fetchedAt: number;
  hasData: boolean;
}

const paletteIndexCache: CommandPaletteIndexCache = {
  managers: [],
  sessions: [],
  poolAccounts: [],
  playbooks: [],
  fetchedAt: 0,
  hasData: false,
};

export function clearCommandPaletteCache(): void {
  paletteIndexCache.managers = [];
  paletteIndexCache.sessions = [];
  paletteIndexCache.poolAccounts = [];
  paletteIndexCache.playbooks = [];
  paletteIndexCache.fetchedAt = 0;
  paletteIndexCache.hasData = false;
}

export function warmCommandPaletteCache(
  partial: Partial<Omit<CommandPaletteIndexCache, "hasData">>,
): void {
  if (partial.managers !== undefined) paletteIndexCache.managers = partial.managers;
  if (partial.sessions !== undefined) paletteIndexCache.sessions = partial.sessions;
  if (partial.poolAccounts !== undefined) paletteIndexCache.poolAccounts = partial.poolAccounts;
  if (partial.playbooks !== undefined) paletteIndexCache.playbooks = partial.playbooks;
  paletteIndexCache.fetchedAt = partial.fetchedAt ?? Date.now();
  paletteIndexCache.hasData = true;
}

function scheduleAfterFirstPaint(callback: () => void): () => void {
  let timerId: number | null = null;
  let frameId: number | null = null;
  let cancelled = false;

  const scheduleTask = () => {
    if (cancelled) return;
    frameId = null;
    timerId = window.setTimeout(() => {
      timerId = null;
      if (!cancelled) callback();
    }, 0);
  };

  if (typeof window.requestAnimationFrame === "function") {
    frameId = window.requestAnimationFrame(scheduleTask);
  } else {
    scheduleTask();
  }

  return () => {
    cancelled = true;
    if (frameId !== null && typeof window.cancelAnimationFrame === "function") {
      window.cancelAnimationFrame(frameId);
      frameId = null;
    }
    if (timerId !== null) {
      window.clearTimeout(timerId);
      timerId = null;
    }
  };
}

function useSafeWaitingGateCount(): number {
  try {
    const count = useWaitingGates();
    return typeof count === "number" && Number.isFinite(count) && count > 0 ? Math.floor(count) : 0;
  } catch {
    return 0;
  }
}

function runtimeBadgeLabel(runtimeType: string): string {
  switch (runtimeType) {
    case "agy":
      return "AGY";
    case "claude-code":
      return "Claude";
    case "codex":
      return "Codex";
    case "grok":
      return "Grok";
    default:
      return runtimeType ? runtimeType.toUpperCase() : "POOL";
  }
}

function isAccountCoolingDown(account: ProviderPoolAccount): boolean {
  return Array.isArray(account.cooldowns) && account.cooldowns.length > 0;
}

function formatPoolRemaining(account: ProviderPoolAccount, locale: Locale): string | null {
  const valid = (account.windows ?? []).filter(
    (w) => w.utilization !== null && Number.isFinite(w.utilization),
  );
  if (valid.length === 0) return null;
  const primary = valid.filter(
    (w) =>
      (w.quota_group || "").toLowerCase() === "gemini"
      || w.window_name.toLowerCase().startsWith("agy_gemini"),
  );
  const chosen = (primary.length > 0 ? primary : valid)
    .slice()
    .sort((a, b) => (a.window_minutes ?? Number.MAX_SAFE_INTEGER) - (b.window_minutes ?? Number.MAX_SAFE_INTEGER))
    .slice(0, 2);
  const parts = chosen.map((w) => {
    const rem = Math.max(0, Math.min(100, 100 - Math.round((w.utilization ?? 0) * 100)));
    const tag =
      w.window_minutes === 300 || w.window_name.endsWith("_5h")
        ? "5h"
        : w.window_minutes === 10080 || w.window_name.endsWith("_weekly")
          ? locale === "zh" ? "周" : "7d"
          : w.window_minutes === 43200 || w.window_name.endsWith("_monthly")
            ? locale === "zh" ? "月" : "30d"
            : "";
    if (locale === "zh") {
      return tag ? `${tag} 剩余 ${rem}%` : `剩余 ${rem}%`;
    }
    return tag ? `${tag} ${rem}% left` : `${rem}% left`;
  });
  return parts.length > 0 ? parts.join(" · ") : null;
}

function normalizeCompact(text: string): string {
  return text.replace(/[-_/\s]+/g, "");
}

function matchesPaletteQuery(haystack: string, tokens: string[]): boolean {
  const lower = haystack.toLowerCase();
  const spaced = lower.replace(/[-_/]+/g, " ");
  const compact = normalizeCompact(lower);
  return tokens.every((tok) => {
    if (lower.includes(tok) || spaced.includes(tok)) return true;
    const compactTok = normalizeCompact(tok);
    return compactTok.length > 0 && compact.includes(compactTok);
  });
}

function badgeClassName(tone: BadgeTone = "default"): string {
  if (tone === "warning") {
    return "border-warning/35 bg-warning/15 text-warning";
  }
  if (tone === "danger") {
    return "border-destructive/35 bg-destructive/15 text-destructive";
  }
  return "border-border bg-muted/70 text-muted-foreground";
}

export function CommandPalette({
  open,
  onClose,
  onNavigatePage,
  onNavigateWork,
  onOpenSettings,
}: {
  open: boolean;
  onClose: () => void;
  onNavigatePage: (page: Page) => void;
  onNavigateWork: (sub: string) => void;
  onOpenSettings: (page: SettingsPageId) => void;
}) {
  const { locale, explicitLocale, tx } = useWorkLocale();
  const { setPreference } = useThemePreference();
  const waitingGatesCount = useSafeWaitingGateCount();
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const [managers, setManagers] = useState<ManagerRosterItem[]>(() => paletteIndexCache.managers);
  const [sessions, setSessions] = useState<CommandPaletteSessionEntry[]>(() => paletteIndexCache.sessions);
  const [poolAccounts, setPoolAccounts] = useState<ProviderPoolAccount[]>(() => paletteIndexCache.poolAccounts);
  const [playbooks, setPlaybooks] = useState<DigitalEmployeePlaybook[]>(() => paletteIndexCache.playbooks);
  const [taskMatches, setTaskMatches] = useState<SelectCandidate[]>([]);
  const [traceMatches, setTraceMatches] = useState<LlmTraceSearchItem[]>([]);
  const [searchingTasks, setSearchingTasks] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  // Focus immediately on Frame 1 before paint so Cmd+K is interactive in <16ms.
  useLayoutEffect(() => {
    if (!open) return;
    inputRef.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setIndex(0);
    setTaskMatches([]);

    if (paletteIndexCache.hasData) {
      setManagers(paletteIndexCache.managers);
      setSessions(paletteIndexCache.sessions);
      setPoolAccounts(paletteIndexCache.poolAccounts);
      setPlaybooks(paletteIndexCache.playbooks);
      if (Date.now() - paletteIndexCache.fetchedAt < COMMAND_PALETTE_CACHE_TTL_MS) {
        return;
      }
    }

    const ctrl = new AbortController();
    let live = true;

    // Zero blocking HTTP requests on open: refresh stale index lazily after first paint (rAF -> setTimeout(0)).
    const cancelSchedule = scheduleAfterFirstPaint(() => {
      if (!live || ctrl.signal.aborted) return;

      const rosterTask = fetchManagerRoster(ctrl.signal).then(async (roster) => {
        if (!live || ctrl.signal.aborted) return;
        paletteIndexCache.managers = roster;
        setManagers(roster);
        const rosterNames = new Map(roster.map((m) => [m.id, m.name]));
        const sessionBatches = await Promise.all(
          roster.slice(0, 6).map(async (m) => {
            const rows = await fetchUnifiedManagerSessions(m.id, ctrl.signal).catch(() => []);
            return rows.slice(0, 8).map((session) => {
              const targetMgrId = session.originManagerId || m.id;
              const targetMgrName = session.originManagerLabel || rosterNames.get(targetMgrId) || m.name;
              return { managerId: targetMgrId, managerName: targetMgrName, session };
            });
          }),
        );
        if (!live || ctrl.signal.aborted) return;
        const seen = new Set<string>();
        const flat = sessionBatches
          .flat()
          .filter((entry) => {
            if (entry.session.state === "archived") return false;
            const key = `${entry.managerId}:${entry.session.sessionId}`;
            if (seen.has(key)) return false;
            seen.add(key);
            return true;
          })
          .sort((a, b) => {
            const ta = a.session.lastActivityAt ? Date.parse(a.session.lastActivityAt) || 0 : 0;
            const tb = b.session.lastActivityAt ? Date.parse(b.session.lastActivityAt) || 0 : 0;
            return tb - ta;
          });
        paletteIndexCache.sessions = flat;
        setSessions(flat);
      }).catch(() => {});

      const poolTask = fetchProviderPoolAccounts(undefined, ctrl.signal)
        .then((rows) => {
          if (!live || ctrl.signal.aborted) return;
          const next = Array.isArray(rows) ? rows : [];
          paletteIndexCache.poolAccounts = next;
          setPoolAccounts(next);
        })
        .catch(() => {
          if (live && !ctrl.signal.aborted) {
            paletteIndexCache.poolAccounts = [];
            setPoolAccounts([]);
          }
        });

      const playbooksTask = listPlaybooks("manager", ctrl.signal)
        .then((rows) => {
          if (!live || ctrl.signal.aborted) return;
          const next = Array.isArray(rows) ? rows : [];
          paletteIndexCache.playbooks = next;
          setPlaybooks(next);
        })
        .catch(() => {
          if (live && !ctrl.signal.aborted) {
            paletteIndexCache.playbooks = [];
            setPlaybooks([]);
          }
        });

      void Promise.all([rosterTask, poolTask, playbooksTask]).then(() => {
        if (!live || ctrl.signal.aborted) return;
        paletteIndexCache.hasData = true;
        paletteIndexCache.fetchedAt = Date.now();
      });
    });

    return () => {
      live = false;
      cancelSchedule();
      ctrl.abort();
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const trimmed = query.trim();
    if (!trimmed) {
      setTaskMatches([]);
      setTraceMatches([]);
      setSearchingTasks(false);
      return;
    }
    const ctrl = new AbortController();
    setSearchingTasks(true);
    const timer = window.setTimeout(() => {
      const tasksPromise = tasksSelect({ selection: trimmed }, ctrl.signal).then((res) => {
        if (ctrl.signal.aborted) return;
        const rows = res.kind === "one" && res.task ? [res.task] : res.kind === "candidates" ? (res.candidates ?? []) : [];
        setTaskMatches(rows);
      }).catch(() => {
        if (!ctrl.signal.aborted) setTaskMatches([]);
      });
      const tracesPromise = trimmed.length >= 2
        ? searchLlmTraces({ query: trimmed, limit: 8 }, ctrl.signal).then((res) => {
            if (!ctrl.signal.aborted) setTraceMatches(res.items ?? []);
          }).catch(() => {
            if (!ctrl.signal.aborted) setTraceMatches([]);
          })
        : Promise.resolve().then(() => {
            if (!ctrl.signal.aborted) setTraceMatches([]);
          });
      void Promise.all([tasksPromise, tracesPromise]).finally(() => {
        if (!ctrl.signal.aborted) setSearchingTasks(false);
      });
    }, DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
      ctrl.abort();
    };
  }, [open, query]);

  const items = useMemo<PaletteItem[]>(() => {
    const out: PaletteItem[] = [];
    const roster = managers.length > 0 ? managers : [{ id: "manager", name: tx("秘书", "Secretary"), enabled: true }];
    const groupGates = tx("待审批关卡", "Waiting Gates");
    const groupActions = tx("快捷动作", "Quick Actions");
    const groupWorktrees = tx("Worktree 工作区", "Worktrees");
    const groupFiles = tx("当前变更文件", "Changed Files");
    const groupAgents = tx("Bots", "Bots");
    const groupSessions = tx("最近会话", "Recent sessions");
    const groupPool = tx("多账号配额池", "Account Pool");
    const groupPlaybooks = tx("Bot Playbook", "Bot Playbooks");
    const groupTasks = tx("任务", "Tasks");
    const groupTraces = tx("LLM Traces", "LLM Traces");
    const groupNav = tx("导航与设置", "Navigation & settings");
    const groupTheme = tx("外观主题", "Appearance");

    if (waitingGatesCount > 0) {
      out.push({
        id: "waiting-gates:review",
        groupId: "gates",
        group: groupGates,
        title: tx(
          `处理 ${waitingGatesCount} 个待审批关卡`,
          `Review ${waitingGatesCount} waiting approval ${waitingGatesCount === 1 ? "gate" : "gates"}`,
        ),
        subtitle: tx("有待人工确认的阻断关卡，立即前往审批处理", "Action required · Jump to open user approval gates"),
        badge: String(waitingGatesCount),
        badgeTone: "warning",
        keywords: "waiting gates approval review pending 审批 待审批 关卡 门禁 人工确认",
        icon: ShieldAlert,
        run: () => onNavigateWork("view/gates"),
      });
    }

    const nextLocale: Locale = locale === "zh" ? "en" : "zh";
    out.push(
      {
        id: "action:import-cli-session",
        groupId: "actions",
        group: groupActions,
        title: tx("导入本机 CLI 会话", "Import Local CLI Session"),
        subtitle: tx(
          "从 Claude Code、Codex、Agy、Pi 或 Grok 历史会话导入到工作台",
          "Import a local Claude Code, Codex, Agy, Pi, or Grok session into Work",
        ),
        keywords: "import session cli claude codex agy pi grok transcript paseo 导入 会话 历史 续聊",
        icon: FolderInput,
        run: () => {
          onNavigatePage("work");
          window.setTimeout(() => dispatchOpenImportSession(), 40);
        },
      },
      {
        id: "action:toggle-locale",
        groupId: "actions",
        group: groupActions,
        title: locale === "zh" ? "切换语言：English" : "Switch language: 中文",
        subtitle: tx("当前：中文 · 切换为英文界面", "Current: English · Switch to Chinese UI"),
        keywords: "language locale i18n zh en chinese english 中文 英文 语言 切换语言 切换界面语言",
        icon: Languages,
        run: () => {
          applyLocale(nextLocale);
        },
      },
      {
        id: "action:poll-pool-usage",
        groupId: "actions",
        group: groupActions,
        title: tx("刷新全部多账号配额池", "Refresh all pooled account quotas"),
        subtitle: tx("触发 OAuth 账号池即时额度采集与状态同步", "Poll live quota usage across all pooled OAuth accounts"),
        keywords: "refresh poll pool quota usage oauth account 多账号 配额池 刷新 额度",
        icon: RefreshCw,
        run: async () => {
          await pollPoolUsage({}).catch(() => {});
        },
      },
      {
        id: "action:jump-gates",
        groupId: "actions",
        group: groupActions,
        title: tx("前往人工审批关卡", "Go to User Gates"),
        subtitle: tx("旧版视图 · 查看待审批与历史人工关卡", "Legacy · Inspect pending and historical user approval gates"),
        badge: tx("旧版", "Legacy"),
        keywords: "user gates approval legacy 审批 关卡 门禁 人工审批 旧版",
        icon: MessageCircleQuestion,
        run: () => onNavigateWork("view/gates"),
      },
      {
        id: "action:jump-ledger",
        groupId: "actions",
        group: groupActions,
        title: tx("前往工作账本", "Go to Work Ledger"),
        subtitle: tx("旧版视图 · 查看待跟进事项、承诺与账本记录", "Legacy · Review tracked obligations and work ledger entries"),
        badge: tx("旧版", "Legacy"),
        keywords: "work ledger obligations legacy 账本 工作账本 跟踪 旧版",
        icon: ClipboardList,
        run: () => onNavigateWork("view/ledger"),
      },
      {
        id: "action:jump-schedules",
        groupId: "actions",
        group: groupActions,
        title: tx("前往定时任务", "Go to Schedules"),
        subtitle: tx("旧版视图 · 管理周期调度任务与执行计划", "Legacy · Manage recurring schedules and upcoming runs"),
        badge: tx("旧版", "Legacy"),
        keywords: "schedules cron timer legacy 定时 定时任务 调度 旧版",
        icon: CalendarClock,
        run: () => onNavigateWork("view/schedules"),
      },
      {
        id: "action:jump-provider-pool",
        groupId: "actions",
        group: groupActions,
        title: tx("打开多账号登录池", "Open Provider Login Pool"),
        subtitle: tx("管理 OAuth 登录池账号、配额与冷却策略", "Manage OAuth login pool accounts, quotas, and cooldowns"),
        keywords: "provider login pool oauth accounts providers 供应商 多账号 登录池 账号池",
        icon: KeyRound,
        run: () => onOpenSettings("providers"),
      },
      {
        id: "action:workbench-open-diff",
        groupId: "actions",
        group: groupActions,
        title: tx("打开 Live Diff 审阅面板", "Open Live Diff Pane"),
        subtitle: tx("切换或聚焦当前 Worktree 的实时代码 Diff 与行内评论", "Focus Live Git Diff & inline comments in the active worktree"),
        keywords: "live diff git code review inline comments 改动 代码审阅 差异",
        icon: FileCode2,
        run: () => {
          window.dispatchEvent(new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, { detail: { pane: "diff" } }));
        },
      },
      {
        id: "action:workbench-open-terminal",
        groupId: "actions",
        group: groupActions,
        title: tx("切换到工作台终端面板", "Switch to Terminal Pane"),
        subtitle: tx("聚焦当前 Worktree 的保活终端（保留历史缓冲）", "Focus keep-alive terminal in the active worktree"),
        keywords: "terminal shell pty console 终端 命令行",
        icon: Terminal,
        run: () => {
          window.dispatchEvent(new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, { detail: { pane: "terminal" } }));
        },
      },
      {
        id: "action:workbench-open-browser",
        groupId: "actions",
        group: groupActions,
        title: tx("打开内置浏览器面板", "Open Embedded Browser Pane"),
        subtitle: tx("在工作台内打开嵌入式浏览器并支持元素标注", "Open embedded browser pane with element annotations"),
        keywords: "embedded browser preview annotation 浏览器 预览 标注",
        icon: Compass,
        run: () => {
          window.dispatchEvent(new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, { detail: { pane: "browser" } }));
        },
      },
      {
        id: "action:workbench-toggle-split",
        groupId: "actions",
        group: groupActions,
        title: tx("切换工作台双分屏布局", "Toggle Split-2 Workbench Layout"),
        subtitle: tx("并排查看对话与 Live Diff / 终端 / 浏览器", "View Chat side-by-side with Diff, Terminal, or Browser"),
        keywords: "split pane layout dual two columns 分屏 双分屏 布局",
        icon: Columns2,
        run: () => {
          window.dispatchEvent(new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, { detail: { layout: "split-2" } }));
        },
      },
      {
        id: "action:workbench-grid-4",
        groupId: "actions",
        group: groupActions,
        title: tx("切换工作台四分屏布局", "Switch to 4-Pane Workbench Grid"),
        subtitle: tx("同时展示对话、Live Diff、终端与内置浏览器（Keep-Alive）", "Show Chat, Live Diff, Terminal, and Browser simultaneously"),
        keywords: "grid four pane 4-pane workbench 四分屏 工作台 多分屏",
        icon: LayoutGrid,
        run: () => {
          window.dispatchEvent(new CustomEvent(WORKBENCH_FOCUS_PANE_EVENT, { detail: { layout: "grid-4" } }));
        },
      },
    );

    const workspaceTabs = loadWorkspaceTabsState().tabs;
    for (const wt of workspaceTabs) {
      out.push({
        id: `worktree:${wt.id}`,
        groupId: "worktrees",
        group: groupWorktrees,
        title: wt.title,
        subtitle: [wt.botName, wt.workDir].filter(Boolean).join(" · ") || wt.sub,
        badge: wt.runtimeState === "working"
          ? tx("运行中", "Working")
          : wt.runtimeState === "needs_you"
            ? tx("待处理", "Needs you")
            : undefined,
        badgeTone: wt.runtimeState === "needs_you" ? "warning" : "default",
        keywords: `worktree workspace branch tab 工作区 分支 ${wt.title} ${wt.sub} ${wt.workDir ?? ""} ${wt.botName ?? ""}`,
        icon: GitBranch,
        run: () => onNavigateWork(wt.sub),
      });
    }

    const changedFiles = activeWorkbenchPaletteContext.changedFiles ?? [];
    for (const filePath of changedFiles) {
      const shortName = filePath.split("/").pop() || filePath;
      out.push({
        id: `changed-file:${filePath}`,
        groupId: "files",
        group: groupFiles,
        title: shortName,
        subtitle: activeWorkbenchPaletteContext.branch
          ? `${filePath} · ${activeWorkbenchPaletteContext.branch}`
          : filePath,
        keywords: `file diff changed 变更文件 文件 ${filePath} ${shortName}`,
        icon: FileCode2,
        run: () => {
          window.dispatchEvent(
            new CustomEvent(WORKBENCH_JUMP_DIFF_EVENT, {
              detail: { worktreeKey: activeWorkbenchPaletteContext.worktreeKey ?? undefined, filePath },
            }),
          );
          window.dispatchEvent(
            new CustomEvent(WORKBENCH_OPEN_DIFF_FILE_EVENT, {
              detail: { filePath },
            }),
          );
        },
      });
    }

    for (const agent of roster) {
      const displayName = formatEmployeeDisplayName({ id: agent.id, name: agent.name }, locale);
      out.push({
        id: `agent:${agent.id}`,
        groupId: "agents",
        group: groupAgents,
        title: displayName,
        subtitle: agent.id === "manager"
          ? tx("默认协调者 · 打开当前会话", "Default Coordinator · Open current session")
          : tx(`${agent.id} · 打开当前会话`, `${agent.id} · Open current session`),
        keywords: `${displayName} ${agent.name} ${agent.id} bot agent manager secretary 秘书 协调者 管家 智能体`,
        icon: Bot,
        run: () => onNavigateWork(workManagerSub(agent.id)),
      });
      out.push({
        id: `agent-new:${agent.id}`,
        groupId: "agents",
        group: groupAgents,
        title: tx(`与「${displayName}」新建会话`, `New session with ${displayName}`),
        subtitle: tx("创建全新对话并立即输入", "Start a fresh conversation"),
        keywords: `new session 新建会话 ${displayName} ${agent.name} ${agent.id}`,
        icon: Plus,
        run: async () => {
          const sid = await createNewAgentSession(agent.id);
          onNavigateWork(workManagerSub(agent.id, sid));
        },
      });
    }

    for (const entry of sessions) {
      const mgrDisplay = formatEmployeeDisplayName({ id: entry.managerId, name: entry.managerName }, locale);
      out.push({
        id: `session:${entry.managerId}:${entry.session.sessionId}`,
        groupId: "sessions",
        group: groupSessions,
        title: entry.session.title,
        subtitle: `${mgrDisplay} · ${channelBadgeLabel(entry.session.channel, locale)} · ${tx(
          `${entry.session.messageCount} 条`,
          `${entry.session.messageCount} ${entry.session.messageCount === 1 ? "msg" : "msgs"}`,
        )}`,
        keywords: `${entry.session.title} ${entry.session.preview} ${mgrDisplay} ${entry.managerName} ${entry.session.sessionId} ${entry.session.channel}`,
        icon: MessageSquare,
        run: () => onNavigateWork(workManagerSub(entry.managerId, entry.session.sessionId)),
      });
    }

    for (const account of poolAccounts) {
      const coolingDown = isAccountCoolingDown(account);
      const runtimeBadge = runtimeBadgeLabel(account.runtime_type);
      const label = account.label?.trim() || account.email_hint?.trim() || account.account_id;
      const remainingText = formatPoolRemaining(account, locale);
      const statusSubtitle = coolingDown
        ? [remainingText, tx("冷却中 · 回车立即清除冷却", "Cooling down · Select to clear cooldown")]
            .filter(Boolean)
            .join(" · ")
        : account.status === "signed_out"
          ? tx("未登录 · 打开登录池重新授权", "Signed out · Open provider login pool")
          : account.status === "paused"
            ? [remainingText, tx("已暂停 · 打开登录池管理", "Paused · Open provider login pool")]
                .filter(Boolean)
                .join(" · ")
            : remainingText
              ? `${remainingText} · ${tx("打开多账号登录池", "Open provider login pool")}`
              : tx("配额待采集 · 打开多账号登录池", "Quota pending · Open provider login pool");

      out.push({
        id: `pool:${account.account_id}`,
        groupId: "pool",
        group: groupPool,
        title: label,
        subtitle: statusSubtitle,
        badge: coolingDown
          ? `${runtimeBadge} · ${tx("冷却中", "Cooling down")}`
          : remainingText
            ? `${runtimeBadge} · ${remainingText}`
            : runtimeBadge,
        badgeTone: coolingDown ? "warning" : account.status === "signed_out" ? "danger" : "default",
        keywords: `${runtimeBadge} ${account.runtime_type} ${label} ${account.email_hint ?? ""} ${account.provider_id} ${account.account_id} ${
          coolingDown ? "cooldown cooling clear 冷却 解除冷却" : "quota active 配额"
        } pool account 多账号 配额池`,
        icon: KeyRound,
        run: coolingDown
          ? async () => {
              await clearPoolCooldown(account.account_id).catch(() => {});
            }
          : () => onOpenSettings("providers"),
      });
    }

    for (const pb of playbooks) {
      const triggerList = Array.isArray(pb.trigger_keywords) ? pb.trigger_keywords : [];
      const requiredTools = Array.isArray(pb.required_tools) ? pb.required_tools : [];
      const subtitleParts = [
        pb.slug,
        triggerList.length > 0 ? triggerList.slice(0, 4).join(", ") : "",
        pb.enabled === false ? tx("已停用", "Disabled") : "",
      ].filter(Boolean);
      out.push({
        id: `playbook:${pb.playbook_id}`,
        groupId: "playbooks",
        group: groupPlaybooks,
        title: pb.title || pb.slug,
        subtitle: subtitleParts.join(" · ") || undefined,
        badge: pb.stakes_level,
        badgeTone: pb.stakes_level === "critical" ? "danger" : pb.stakes_level === "high" ? "warning" : "default",
        keywords: `${pb.title} ${pb.slug} ${triggerList.join(" ")} ${requiredTools.join(" ")} ${pb.stakes_level} playbook sop 数字员工 手册`,
        icon: BookOpen,
        run: () => onNavigatePage("employee"),
      });
    }

    for (const task of taskMatches) {
      out.push({
        id: `task:${task.task_id}`,
        groupId: "tasks",
        group: groupTasks,
        title: taskTitle(task.title, undefined, task.task_id, locale),
        subtitle: `${task.project_name ? `${task.project_name} · ` : ""}${workStatusLabel(task.status, locale)}`,
        keywords: `${task.title ?? ""} ${task.task_id} ${task.project_name ?? ""} ${task.status}`,
        icon: ListTodo,
        run: () => onNavigateWork(`task/${encodeURIComponent(task.task_id)}`),
      });
    }

    for (const trace of traceMatches) {
      const targetTaskId = trace.task_id;
      out.push({
        id: `trace:${String(trace.id)}`,
        groupId: "traces",
        group: groupTraces,
        title: `#${String(trace.id)} · ${trace.model || "LLM"}`,
        subtitle: [trace.snippet, trace.tool_names.slice(0, 3).join(", "), `${trace.duration_ms}ms`]
          .filter(Boolean)
          .join(" · "),
        badge: trace.error ? tx("错误", "Error") : trace.cache_miss ? "Miss" : undefined,
        badgeTone: trace.error ? "danger" : trace.cache_miss ? "warning" : "default",
        keywords: `trace llm prompt ${String(trace.id)} ${trace.model} ${trace.snippet} ${trace.tool_names.join(" ")}`,
        icon: Activity,
        run: () => {
          if (targetTaskId) {
            const rawId = typeof trace.id === "number" ? trace.id : Number(String(trace.id).trim());
            const reqParam =
              Number.isSafeInteger(rawId) && rawId > 0 ? `&request=${encodeURIComponent(String(rawId))}` : "";
            window.location.hash = `tasks/${encodeURIComponent(targetTaskId)}?inspector=trace${reqParam}`;
          }
        },
      });
    }

    const pages: { page: Page; label: string; subtitle?: string; badge?: string; icon: React.ElementType; kw: string }[] = [
      {
        page: "work-items",
        label: explicitLocale === "en" ? "Work Items" : explicitLocale === "zh" ? "工作项" : "Work Items 工作项",
        subtitle: tx("统一待办、门禁回复与跟进事项", "Unified decisions, gates, and active items"),
        icon: ListChecks,
        kw: "work items work-items attention gates ledger todo 待办 工作项 门禁 审批 关注 账本",
      },
      {
        page: "automations",
        label: explicitLocale === "en" ? "Automations" : explicitLocale === "zh" ? "自动化" : "Automations 自动化",
        subtitle: tx("事件驱动自动化、Watch PR 与定时调度", "Event automations, Watch PR, and schedules"),
        icon: Zap,
        kw: "automations schedules cron watch pr 自动化 定时 定时任务 调度",
      },
      {
        page: "work",
        label: explicitLocale === "en" ? "Work" : explicitLocale === "zh" ? "工作台" : "Work 工作台",
        icon: Layers,
        kw: "work 工作台 agent session",
      },
      {
        page: "employee",
        label: tx("Bots", "Bots"),
        icon: Bot,
        kw: "bots bot digital employee 数字员工 playbook watch triage studio 盯防 职责手册 分诊",
      },
      {
        page: "dashboard",
        label: explicitLocale === "en" ? "Dashboard" : explicitLocale === "zh" ? "概览" : "Dashboard 概览",
        icon: LayoutDashboard,
        kw: "dashboard 概览 首页 overview",
      },
      {
        page: "tasks",
        label: explicitLocale === "en" ? "Tasks" : explicitLocale === "zh" ? "任务列表" : "Tasks 任务列表",
        icon: ListTodo,
        kw: "tasks 任务",
      },
      {
        page: "gates",
        label: explicitLocale === "en" ? "User Gates" : explicitLocale === "zh" ? "人工审批" : "User Gates 人工审批",
        subtitle: tx("旧版视图", "Legacy view"),
        badge: tx("旧版", "Legacy"),
        icon: MessageCircleQuestion,
        kw: "gates legacy 审批 关卡 门禁 旧版",
      },
      {
        page: "schedules",
        label: explicitLocale === "en" ? "Schedules" : explicitLocale === "zh" ? "定时任务" : "Schedules 定时任务",
        subtitle: tx("旧版视图", "Legacy view"),
        badge: tx("旧版", "Legacy"),
        icon: CalendarClock,
        kw: "schedules legacy 定时 定时任务 调度 旧版",
      },
      {
        page: "ledger",
        label: explicitLocale === "en" ? "Ledger" : explicitLocale === "zh" ? "账本" : "Ledger 账本",
        subtitle: tx("旧版视图", "Legacy view"),
        badge: tx("旧版", "Legacy"),
        icon: ClipboardList,
        kw: "ledger legacy 账本 工作账本 旧版",
      },
    ];
    for (const p of pages) {
      out.push({
        id: `page:${p.page}`,
        groupId: "navigation",
        group: groupNav,
        title: p.label,
        subtitle: p.subtitle,
        badge: p.badge,
        keywords: `${p.label} ${p.kw}`,
        icon: p.icon,
        run: () => onNavigatePage(p.page),
      });
    }

    for (const sp of SETTINGS_PAGES) {
      const settingsLabel = explicitLocale === "zh" ? sp.labelZh : explicitLocale === "en" ? sp.labelEn : sp.label;
      out.push({
        id: `settings:${sp.id}`,
        groupId: "navigation",
        group: groupNav,
        title: `${tx("设置", "Settings")} · ${settingsLabel}`,
        keywords: `settings 设置 ${sp.id} ${sp.label} ${sp.labelEn} ${sp.labelZh}`,
        icon: Sliders,
        run: () => onOpenSettings(sp.id),
      });
    }

    const themes: { value: ThemePreference; label: string; icon: React.ElementType }[] = [
      { value: "light", label: tx("切换到浅色主题", "Switch to Light theme"), icon: Sun },
      { value: "dark", label: tx("切换到柔深色主题", "Switch to Dark theme"), icon: Moon },
      { value: "system", label: tx("跟随系统外观主题", "Follow system appearance"), icon: Monitor },
    ];
    for (const t of themes) {
      out.push({
        id: `theme:${t.value}`,
        groupId: "theme",
        group: groupTheme,
        title: t.label,
        keywords: `theme 主题 外观 light dark system ${t.value} ${t.label}`,
        icon: t.icon,
        run: () => setPreference(t.value),
      });
    }

    const q = query.trim().toLowerCase();
    if (!q) {
      const dynamicCounts: Record<"sessions" | "pool" | "playbooks" | "worktrees" | "files", number> = {
        sessions: 0,
        pool: 0,
        playbooks: 0,
        worktrees: 0,
        files: 0,
      };
      const preview: PaletteItem[] = [];
      for (const item of out) {
        if (
          item.groupId === "sessions"
          || item.groupId === "pool"
          || item.groupId === "playbooks"
          || item.groupId === "worktrees"
          || item.groupId === "files"
        ) {
          if (dynamicCounts[item.groupId] >= EMPTY_QUERY_DYNAMIC_GROUP_CAP) continue;
          dynamicCounts[item.groupId] += 1;
        }
        preview.push(item);
        if (preview.length >= EMPTY_QUERY_TOTAL_CAP) break;
      }
      return preview;
    }

    const tokens = q.split(/\s+/).filter(Boolean);
    return out.filter((item) => {
      if (item.groupId === "tasks") return true;
      const haystack = `${item.title} ${item.subtitle ?? ""} ${item.badge ?? ""} ${item.keywords}`;
      return matchesPaletteQuery(haystack, tokens);
    });
  }, [
    waitingGatesCount,
    managers,
    sessions,
    poolAccounts,
    playbooks,
    taskMatches,
    query,
    locale,
    explicitLocale,
    tx,
    onNavigatePage,
    onNavigateWork,
    onOpenSettings,
    setPreference,
  ]);

  const safeIndex = items.length === 0 ? 0 : Math.min(index, items.length - 1);

  const execute = (item: PaletteItem) => {
    onClose();
    void item.run();
  };

  const onKeyDown = (event: ReactKey) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (items.length > 0) setIndex((i) => (i + 1) % items.length);
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      if (items.length > 0) setIndex((i) => (i - 1 + items.length) % items.length);
      return;
    }
    if (event.key === "Enter" && items[safeIndex]) {
      event.preventDefault();
      execute(items[safeIndex]);
    }
  };

  if (!open) return null;

  let lastGroup = "";
  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/45 px-4 pt-[12dvh] backdrop-blur-[2px]"
      onMouseDown={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={tx("全局命令面板", "Command palette")}
        onMouseDown={(event) => event.stopPropagation()}
        onKeyDown={onKeyDown}
        className="flex max-h-[68dvh] w-full max-w-xl flex-col overflow-hidden rounded-xl border border-border bg-card shadow-2xl"
      >
        <div className="flex items-center gap-2.5 border-b border-border px-3.5 py-2.5">
          <Search className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => { setQuery(e.target.value); setIndex(0); }}
            placeholder={tx(
              "搜索智能体、会话、配额池、Playbook、任务或快捷动作…",
              "Search agents, sessions, account pool, playbooks, tasks, or actions…",
            )}
            aria-label={tx("搜索命令、智能体、会话或任务", "Search commands, agents, sessions, or tasks")}
            className="min-w-0 flex-1 bg-transparent text-sm text-foreground placeholder:text-muted-foreground outline-none"
          />
          <kbd className="rounded border border-border bg-muted/60 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
            ESC
          </kbd>
        </div>

        <div role="listbox" aria-label={tx("匹配结果", "Matching results")} className="min-h-0 flex-1 overflow-y-auto p-1.5">
          {searchingTasks && query.trim() && (
            <p role="status" className="px-2.5 py-1.5 text-xs text-muted-foreground">{tx("正在检索任务…", "Searching tasks…")}</p>
          )}
          {items.length === 0 && !searchingTasks && (
            <p className="px-3 py-6 text-center text-sm text-muted-foreground">{tx("没有找到匹配项", "No matching results")}</p>
          )}
          {items.map((item, rowIndex) => {
            const Icon = item.icon;
            const showGroup = item.group !== lastGroup;
            lastGroup = item.group;
            const active = rowIndex === safeIndex;
            const iconTone = item.badgeTone === "warning"
              ? "text-warning"
              : item.badgeTone === "danger"
                ? "text-destructive"
                : active
                  ? "text-primary"
                  : "text-muted-foreground";
            return (
              <div key={item.id}>
                {showGroup && (
                  <div
                    data-palette-group={item.groupId}
                    className="px-2.5 pb-1 pt-2 text-[11px] font-medium text-muted-foreground"
                  >
                    {item.group}
                  </div>
                )}
                <button
                  type="button"
                  role="option"
                  aria-selected={active}
                  onMouseEnter={() => setIndex(rowIndex)}
                  onClick={() => execute(item)}
                  className={cn(
                    "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-sm transition-colors",
                    active ? "bg-primary/12 text-foreground" : "text-foreground/85 hover:bg-accent/70",
                  )}
                >
                  <Icon className={cn("h-4 w-4 shrink-0", iconTone)} aria-hidden="true" />
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-medium">{item.title}</div>
                    {item.subtitle && (
                      <div className="truncate text-xs text-muted-foreground">{item.subtitle}</div>
                    )}
                  </div>
                  {item.badge && (
                    <span
                      className={cn(
                        "shrink-0 rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium tabular-nums",
                        badgeClassName(item.badgeTone),
                      )}
                    >
                      {item.badge}
                    </span>
                  )}
                </button>
              </div>
            );
          })}
        </div>

        <div className="flex items-center justify-between border-t border-border/70 bg-muted/25 px-3.5 py-1.5 text-[11px] text-muted-foreground">
          <span>{tx("↑↓ 选择 · Enter 打开", "↑↓ Navigate · Enter Open")}</span>
          <span>{tx("⌘K 命令面板 · ⌘, 设置", "⌘K Palette · ⌘, Settings")}</span>
        </div>
      </div>
    </div>
  );
}
