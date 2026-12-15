import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKey } from "react";
import {
  Bot,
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
import { SETTINGS_PAGES, type SettingsPageId } from "@/lib/settings-pages";
import { useThemePreference, type ThemePreference } from "@/lib/theme";
import { taskTitle, tasksSelect, workManagerSub, workStatusLabel, type SelectCandidate } from "@/lib/work";
import { cn } from "@/lib/utils";

interface PaletteItem {
  id: string;
  group: "智能体" | "最近会话" | "任务" | "导航与设置" | "外观主题";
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
    const roster = managers.length > 0 ? managers : [{ id: "manager", name: "管家", enabled: true }];

    for (const agent of roster) {
      out.push({
        id: `agent:${agent.id}`,
        group: "智能体",
        title: agent.name,
        subtitle: agent.id === "manager" ? "默认数字员工 · 打开当前会话" : `${agent.id} · 打开当前会话`,
        keywords: `${agent.name} ${agent.id} agent manager 管家 智能体`,
        icon: Bot,
        run: () => onNavigateWork(workManagerSub(agent.id)),
      });
      out.push({
        id: `agent-new:${agent.id}`,
        group: "智能体",
        title: `与「${agent.name}」新建会话`,
        subtitle: "创建全新对话并立即输入",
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
        group: "最近会话",
        title: entry.session.title,
        subtitle: `${entry.managerName} · ${channelBadgeLabel(entry.session.channel)} · ${entry.session.messageCount} 条`,
        keywords: `${entry.session.title} ${entry.session.preview} ${entry.managerName} ${entry.session.sessionId} ${entry.session.channel}`,
        icon: MessageSquare,
        run: () => onNavigateWork(workManagerSub(entry.managerId, entry.session.sessionId)),
      });
    }

    for (const task of taskMatches) {
      out.push({
        id: `task:${task.task_id}`,
        group: "任务",
        title: taskTitle(task.title, undefined, task.task_id),
        subtitle: `${task.project_name ? `${task.project_name} · ` : ""}${workStatusLabel(task.status)}`,
        keywords: `${task.title ?? ""} ${task.task_id} ${task.project_name ?? ""} ${task.status}`,
        icon: ListTodo,
        run: () => onNavigateWork(`task/${encodeURIComponent(task.task_id)}`),
      });
    }

    const pages: { page: Page; label: string; icon: React.ElementType; kw: string }[] = [
      { page: "work", label: "Work 工作台", icon: Layers, kw: "work 工作台 agent session" },
      { page: "dashboard", label: "Dashboard 概览", icon: LayoutDashboard, kw: "dashboard 概览 首页" },
      { page: "tasks", label: "Tasks 任务列表", icon: ListTodo, kw: "tasks 任务" },
      { page: "gates", label: "User Gates 人工审批", icon: MessageCircleQuestion, kw: "gates 审批 关卡" },
    ];
    for (const p of pages) {
      out.push({
        id: `page:${p.page}`,
        group: "导航与设置",
        title: p.label,
        keywords: `${p.label} ${p.kw}`,
        icon: p.icon,
        run: () => onNavigatePage(p.page),
      });
    }

    for (const sp of SETTINGS_PAGES) {
      out.push({
        id: `settings:${sp.id}`,
        group: "导航与设置",
        title: `设置 · ${sp.label}`,
        keywords: `settings 设置 ${sp.id} ${sp.label}`,
        icon: Sliders,
        run: () => onOpenSettings(sp.id),
      });
    }

    const themes: { value: ThemePreference; label: string; icon: React.ElementType }[] = [
      { value: "light", label: "切换到浅色主题", icon: Sun },
      { value: "dark", label: "切换到柔深色主题", icon: Moon },
      { value: "system", label: "跟随系统外观主题", icon: Monitor },
    ];
    for (const t of themes) {
      out.push({
        id: `theme:${t.value}`,
        group: "外观主题",
        title: t.label,
        keywords: `theme 主题 外观 ${t.value} ${t.label}`,
        icon: t.icon,
        run: () => setPreference(t.value),
      });
    }

    const q = query.trim().toLowerCase();
    if (!q) return out.slice(0, 24);
    const tokens = q.split(/\s+/).filter(Boolean);
    return out.filter((item) => {
      if (item.group === "任务") return true;
      const haystack = `${item.title} ${item.subtitle ?? ""} ${item.keywords}`.toLowerCase();
      return tokens.every((tok) => haystack.includes(tok));
    });
  }, [managers, sessions, taskMatches, query, onNavigatePage, onNavigateWork, onOpenSettings, setPreference]);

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
        aria-label="全局命令面板"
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
            placeholder="搜索智能体、会话、任务、设置或操作…"
            aria-label="搜索命令、智能体、会话或任务"
            className="min-w-0 flex-1 bg-transparent text-sm text-foreground placeholder:text-muted-foreground outline-none"
          />
          <kbd className="rounded border border-border bg-muted/60 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
            ESC
          </kbd>
        </div>

        <div role="listbox" aria-label="匹配结果" className="min-h-0 flex-1 overflow-y-auto p-1.5">
          {searchingTasks && query.trim() && (
            <p role="status" className="px-2.5 py-1.5 text-xs text-muted-foreground">正在检索任务…</p>
          )}
          {items.length === 0 && !searchingTasks && (
            <p className="px-3 py-6 text-center text-sm text-muted-foreground">没有找到匹配项</p>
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
          <span>↑↓ 选择 · Enter 打开</span>
          <span>⌘K 命令面板 · ⌘, 设置</span>
        </div>
      </div>
    </div>
  );
}
