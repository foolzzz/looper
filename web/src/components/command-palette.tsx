import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKey } from "react";
import {
  Bot,
  Languages,
  LayoutDashboard,
  Layers,
  ListTodo,
  MessageCircleQuestion,
  MessageSquare,
  Moon,
  Monitor,
  Plus,
  Search,
  Sliders,
  Sun,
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
import { useWorkLocale } from "@/lib/i18n";
import { SETTINGS_PAGES, type SettingsPageId } from "@/lib/settings-pages";
import { useThemePreference, type ThemePreference } from "@/lib/theme";
import { taskTitle, tasksSelect, workManagerSub, workStatusLabel, type SelectCandidate } from "@/lib/work";
import { cn } from "@/lib/utils";

type PaletteGroupId = "agents" | "sessions" | "tasks" | "navigation" | "theme" | "language";

interface PaletteItem {
  id: string;
  groupId: PaletteGroupId;
  group: string;
  title: string;
  subtitle?: string;
  keywords: string;
  icon: React.ElementType;
  run: () => void | Promise<void>;
}

const DEBOUNCE_MS = 160;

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
  const { locale, explicitLocale, setLocale, tx } = useWorkLocale();
  const { setPreference } = useThemePreference();
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const [managers, setManagers] = useState<ManagerRosterItem[]>([]);
  const [sessions, setSessions] = useState<{ managerId: string; managerName: string; session: UnifiedManagerSession }[]>([]);
  const [taskMatches, setTaskMatches] = useState<SelectCandidate[]>([]);
  const [searchingTasks, setSearchingTasks] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setIndex(0);
    setTaskMatches([]);
    const focusTimer = window.setTimeout(() => inputRef.current?.focus(), 0);
    const ctrl = new AbortController();
    let live = true;
    fetchManagerRoster(ctrl.signal).then(async (roster) => {
      if (!live || ctrl.signal.aborted) return;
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
      setSessions(flat);
    }).catch(() => {});
    return () => {
      live = false;
      ctrl.abort();
      window.clearTimeout(focusTimer);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const trimmed = query.trim();
    if (!trimmed) {
      setTaskMatches([]);
      setSearchingTasks(false);
      return;
    }
    const ctrl = new AbortController();
    setSearchingTasks(true);
    const timer = window.setTimeout(() => {
      tasksSelect({ selection: trimmed }, ctrl.signal).then((res) => {
        if (ctrl.signal.aborted) return;
        const rows = res.kind === "one" && res.task ? [res.task] : res.kind === "candidates" ? (res.candidates ?? []) : [];
        setTaskMatches(rows);
        setSearchingTasks(false);
      }).catch(() => {
        if (!ctrl.signal.aborted) {
          setTaskMatches([]);
          setSearchingTasks(false);
        }
      });
    }, DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
      ctrl.abort();
    };
  }, [open, query]);

  const items = useMemo<PaletteItem[]>(() => {
    const out: PaletteItem[] = [];
    const roster = managers.length > 0 ? managers : [{ id: "manager", name: tx("管家", "Manager"), enabled: true }];
    const groupAgents = tx("智能体", "Agents");
    const groupSessions = tx("最近会话", "Recent sessions");
    const groupTasks = tx("任务", "Tasks");
    const groupNav = tx("导航与设置", "Navigation & settings");
    const groupTheme = tx("外观主题", "Appearance");
    const groupLanguage = tx("界面语言", "Language");

    for (const agent of roster) {
      out.push({
        id: `agent:${agent.id}`,
        groupId: "agents",
        group: groupAgents,
        title: agent.name,
        subtitle: agent.id === "manager"
          ? tx("默认数字员工 · 打开当前会话", "Default agent · Open current session")
          : tx(`${agent.id} · 打开当前会话`, `${agent.id} · Open current session`),
        keywords: `${agent.name} ${agent.id} agent manager 管家 智能体`,
        icon: Bot,
        run: () => onNavigateWork(workManagerSub(agent.id)),
      });
      out.push({
        id: `agent-new:${agent.id}`,
        groupId: "agents",
        group: groupAgents,
        title: tx(`与「${agent.name}」新建会话`, `New session with ${agent.name}`),
        subtitle: tx("创建全新对话并立即输入", "Start a fresh conversation"),
        keywords: `new session 新建会话 ${agent.name} ${agent.id}`,
        icon: Plus,
        run: async () => {
          const sid = await createNewAgentSession(agent.id);
          onNavigateWork(workManagerSub(agent.id, sid));
        },
      });
    }

    for (const entry of sessions) {
      out.push({
        id: `session:${entry.managerId}:${entry.session.sessionId}`,
        groupId: "sessions",
        group: groupSessions,
        title: entry.session.title,
        subtitle: `${entry.managerName} · ${channelBadgeLabel(entry.session.channel)} · ${tx(
          `${entry.session.messageCount} 条`,
          `${entry.session.messageCount} ${entry.session.messageCount === 1 ? "msg" : "msgs"}`,
        )}`,
        keywords: `${entry.session.title} ${entry.session.preview} ${entry.managerName} ${entry.session.sessionId} ${entry.session.channel}`,
        icon: MessageSquare,
        run: () => onNavigateWork(workManagerSub(entry.managerId, entry.session.sessionId)),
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

    const pages: { page: Page; label: string; icon: React.ElementType; kw: string }[] = [
      {
        page: "work",
        label: explicitLocale === "en" ? "Work" : explicitLocale === "zh" ? "工作台" : "Work 工作台",
        icon: Layers,
        kw: "work 工作台 agent session",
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
        icon: MessageCircleQuestion,
        kw: "gates 审批 关卡 门禁",
      },
    ];
    for (const p of pages) {
      out.push({
        id: `page:${p.page}`,
        groupId: "navigation",
        group: groupNav,
        title: p.label,
        keywords: `${p.label} ${p.kw}`,
        icon: p.icon,
        run: () => onNavigatePage(p.page),
      });
    }

    for (const sp of SETTINGS_PAGES) {
      out.push({
        id: `settings:${sp.id}`,
        groupId: "navigation",
        group: groupNav,
        title: `${tx("设置", "Settings")} · ${sp.label}`,
        keywords: `settings 设置 ${sp.id} ${sp.label}`,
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

    out.push(
      {
        id: "locale:zh",
        groupId: "language",
        group: groupLanguage,
        title: tx("切换界面语言：中文", "Switch language: 中文 (Chinese)"),
        subtitle: locale === "zh" ? tx("当前语言", "Current language") : undefined,
        keywords: "language locale i18n zh chinese 中文 语言 切换语言",
        icon: Languages,
        run: () => setLocale("zh"),
      },
      {
        id: "locale:en",
        groupId: "language",
        group: groupLanguage,
        title: tx("切换界面语言：English", "Switch language: English"),
        subtitle: locale === "en" ? tx("当前语言", "Current language") : undefined,
        keywords: "language locale i18n en english 英文 语言 切换语言",
        icon: Languages,
        run: () => setLocale("en"),
      },
    );

    const q = query.trim().toLowerCase();
    if (!q) return out.slice(0, 40);
    const tokens = q.split(/\s+/).filter(Boolean);
    return out.filter((item) => {
      if (item.groupId === "tasks") return true;
      const haystack = `${item.title} ${item.subtitle ?? ""} ${item.keywords}`.toLowerCase();
      return tokens.every((tok) => haystack.includes(tok));
    });
  }, [managers, sessions, taskMatches, query, locale, explicitLocale, tx, setLocale, onNavigatePage, onNavigateWork, onOpenSettings, setPreference]);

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
            placeholder={tx("搜索智能体、会话、任务、设置或操作…", "Search agents, sessions, tasks, settings, or actions…")}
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
            return (
              <div key={item.id}>
                {showGroup && (
                  <div className="px-2.5 pb-1 pt-2 text-[11px] font-medium text-muted-foreground">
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
                  <Icon className={cn("h-4 w-4 shrink-0", active ? "text-primary" : "text-muted-foreground")} aria-hidden="true" />
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-medium">{item.title}</div>
                    {item.subtitle && (
                      <div className="truncate text-xs text-muted-foreground">{item.subtitle}</div>
                    )}
                  </div>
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
