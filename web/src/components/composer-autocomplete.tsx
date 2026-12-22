import { BookOpen, FileCode2, Folder, Terminal, Users } from "lucide-react";
import { isExplicitEnglish, useWorkLocale, type Locale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type ComposerSuggestionCategory = "command" | "role" | "playbook" | "file" | "project" | "task";

export interface ComposerSuggestion {
  id: string;
  kind: "slash" | "mention";
  category?: ComposerSuggestionCategory;
  label: string;
  insertText: string;
  description: string;
  keywords?: string[];
}

export interface ComposerMentionItem {
  id: string;
  category?: ComposerSuggestionCategory;
  label: string;
  insertText: string;
  description: string;
  keywords?: string[];
}

interface SlashCommandSpec {
  id: string;
  label: string;
  insertText: string;
  descriptionZh: string;
  descriptionEn: string;
  keywords: string[];
  category: ComposerSuggestionCategory;
}

const MANAGER_SLASH_COMMAND_SPECS: readonly SlashCommandSpec[] = [
  {
    id: "slash:/new",
    label: "/new",
    insertText: "/new",
    descriptionZh: "重置当前会话并开启新对话",
    descriptionEn: "Reset session & start new",
    keywords: ["reset", "clear", "fresh", "重置", "新建", "新对话"],
    category: "command",
  },
  {
    id: "slash:/status",
    label: "/status",
    insertText: "/status",
    descriptionZh: "查看智能体当前运行状态卡",
    descriptionEn: "Show agent status card",
    keywords: ["health", "state", "info", "状态", "运行"],
    category: "command",
  },
  {
    id: "slash:/stop",
    label: "/stop",
    insertText: "/stop",
    descriptionZh: "停止当前正在进行的回复",
    descriptionEn: "Stop current reply",
    keywords: ["abort", "cancel", "interrupt", "停止", "中断", "取消"],
    category: "command",
  },
  {
    id: "slash:/brainstorm",
    label: "/brainstorm",
    insertText: "/brainstorm",
    descriptionZh: "发起多模型脑爆圆桌",
    descriptionEn: "Start multi-model brainstorm",
    keywords: ["roundtable", "round", "debate", "council", "multi-model", "bs", "脑爆", "圆桌", "头脑风暴", "多模型"],
    category: "command",
  },
  {
    id: "slash:/squad",
    label: "/squad",
    insertText: "/squad",
    descriptionZh: "快速组队：多角色异构模型协作",
    descriptionEn: "Quick Squad multi-role team",
    keywords: ["team", "multi-role", "crew", "collab", "组队", "小队", "团队", "异构", "协作"],
    category: "command",
  },
  {
    id: "slash:/fork",
    label: "/fork",
    insertText: "/fork",
    descriptionZh: "从当前进度分叉新会话",
    descriptionEn: "Fork current session",
    keywords: ["branch", "clone", "split", "分叉", "分支", "复制"],
    category: "command",
  },
  {
    id: "slash:/archive",
    label: "/archive",
    insertText: "/archive",
    descriptionZh: "归档当前会话",
    descriptionEn: "Archive current session",
    keywords: ["hide", "close", "store", "归档", "收纳"],
    category: "command",
  },
  {
    id: "slash:/playbook",
    label: "/playbook",
    insertText: "/playbook",
    descriptionZh: "按关键词检索 Bot Playbook",
    descriptionEn: "Search & apply Playbook",
    keywords: ["recipe", "template", "workflow", "pb", "手册", "剧本", "模板", "bot", "数字员工"],
    category: "command",
  },
  {
    id: "slash:/gates",
    label: "/gates",
    insertText: "/gates",
    descriptionZh: "打开待审批关卡列表",
    descriptionEn: "Open waiting user gates",
    keywords: ["approval", "waiting", "confirm", "关卡", "审批", "待审批", "门禁"],
    category: "command",
  },
];

const TASK_SLASH_COMMAND_SPECS: readonly SlashCommandSpec[] = [
  {
    id: "slash:/stop",
    label: "/stop",
    insertText: "/stop",
    descriptionZh: "停止当前任务回合",
    descriptionEn: "Stop current task turn",
    keywords: ["abort", "cancel", "interrupt", "停止", "中断"],
    category: "command",
  },
  {
    id: "slash:/done",
    label: "/done",
    insertText: "/done",
    descriptionZh: "将当前任务标记为已完成",
    descriptionEn: "Mark task as done",
    keywords: ["complete", "finish", "close", "完成", "结束"],
    category: "command",
  },
  {
    id: "slash:/pause",
    label: "/pause",
    insertText: "/pause",
    descriptionZh: "暂停当前任务执行",
    descriptionEn: "Pause task execution",
    keywords: ["hold", "suspend", "wait", "暂停", "挂起"],
    category: "command",
  },
  {
    id: "slash:/steer",
    label: "/steer",
    insertText: "/steer",
    descriptionZh: "中段纠偏：向运行中角色即时插话",
    descriptionEn: "Steer running agent mid-turn",
    keywords: ["redirect", "nudge", "interject", "mid-turn", "纠偏", "插话", "引导", "转向"],
    category: "command",
  },
  {
    id: "slash:/autofix",
    label: "/autofix",
    insertText: "/autofix",
    descriptionZh: "分析失败检查并自动修复",
    descriptionEn: "Analyze failed checks & auto-fix",
    keywords: ["fix", "repair", "ci", "check", "debug", "修复", "自动修复", "检查"],
    category: "command",
  },
  {
    id: "slash:/diff",
    label: "/diff",
    insertText: "/diff",
    descriptionZh: "查看并评审当前代码改动",
    descriptionEn: "Open code diff review",
    keywords: ["changes", "patch", "review", "code", "改动", "差异", "评审"],
    category: "command",
  },
  {
    id: "slash:/room",
    label: "/room",
    insertText: "/room",
    descriptionZh: "查看多角色协作室",
    descriptionEn: "Open multi-role agent room",
    keywords: ["chat", "agents", "discussion", "collab", "协作室", "讨论室", "多角色"],
    category: "command",
  },
];

const BUILTIN_DESCRIPTION_BY_PAIR = new Map<string, { zh: string; en: string }>(
  [...MANAGER_SLASH_COMMAND_SPECS, ...TASK_SLASH_COMMAND_SPECS].flatMap((spec): [string, { zh: string; en: string }][] => {
    const pair = { zh: spec.descriptionZh, en: spec.descriptionEn };
    return [
      [`${spec.id}:${spec.descriptionZh}`, pair],
      [`${spec.id}:${spec.descriptionEn}`, pair],
    ];
  }),
);

function resolveComposerLocale(explicit?: Locale): Locale {
  if (explicit === "zh" || explicit === "en") return explicit;
  return isExplicitEnglish() ? "en" : "zh";
}

function toSlashSuggestion(spec: SlashCommandSpec, locale: Locale): ComposerSuggestion {
  return {
    id: spec.id,
    kind: "slash",
    category: spec.category,
    label: spec.label,
    insertText: spec.insertText,
    description: locale === "en" ? spec.descriptionEn : spec.descriptionZh,
    keywords: spec.keywords,
  };
}

export function getSlashCommands(mode: "manager" | "task", locale?: Locale): ComposerSuggestion[] {
  const activeLocale = resolveComposerLocale(locale);
  const specs = mode === "task" ? TASK_SLASH_COMMAND_SPECS : MANAGER_SLASH_COMMAND_SPECS;
  return specs.map((spec) => toSlashSuggestion(spec, activeLocale));
}

export function inferMentionCategory(item: ComposerMentionItem): ComposerSuggestionCategory {
  if (item.category) return item.category;
  const normalizedLabel = item.label.trim().toLowerCase().replace(/^@/, "");
  const normalizedInsert = item.insertText.trim().toLowerCase().replace(/^@/, "");
  const normalizedId = item.id.trim().toLowerCase();

  if (
    normalizedLabel === "planner"
    || normalizedLabel === "worker"
    || normalizedLabel === "reviewer"
    || normalizedInsert === "planner"
    || normalizedInsert === "worker"
    || normalizedInsert === "reviewer"
    || normalizedId.startsWith("role:")
  ) {
    return "role";
  }

  if (
    normalizedLabel.startsWith("playbook:")
    || normalizedInsert.startsWith("playbook:")
    || normalizedId.startsWith("playbook:")
  ) {
    return "playbook";
  }

  if (
    normalizedLabel.includes("/")
    || normalizedLabel.includes(".")
    || normalizedInsert.includes("/")
    || normalizedInsert.includes(".")
  ) {
    return "file";
  }

  return "project";
}

function matchesSlashFuzzy(spec: SlashCommandSpec, query: string): boolean {
  if (!query) return true;
  if (spec.label.toLowerCase().includes(query)) return true;
  if (spec.descriptionZh.toLowerCase().includes(query)) return true;
  if (spec.descriptionEn.toLowerCase().includes(query)) return true;
  return spec.keywords.some((kw) => kw.toLowerCase().includes(query));
}

/**
 * Compute autocomplete suggestions for `/` slash commands (when typing a non-exact prefix
 * or fuzzy keyword) or `@` mentions (roles / playbooks / files / projects / tasks).
 */
export function computeComposerSuggestions(
  draft: string,
  caret: number,
  mode: "manager" | "task",
  mentions: ComposerMentionItem[],
  locale?: Locale,
): { triggerStart: number; triggerEnd: number; items: ComposerSuggestion[] } | null {
  const activeLocale = resolveComposerLocale(locale);
  const before = draft.slice(0, caret);

  // 1. Slash command at the start of the message.
  if (before.startsWith("/") && !/\s/.test(before) && draft.trim() === before) {
    const specs = mode === "task" ? TASK_SLASH_COMMAND_SPECS : MANAGER_SLASH_COMMAND_SPECS;
    const lower = before.toLowerCase();
    // Do not intercept Enter when user already typed an exact command like `/stop` or `/new`.
    if (specs.some((cmd) => cmd.label === lower)) return null;

    const query = lower.slice(1);
    const prefixMatches = query === ""
      ? specs
      : specs.filter((cmd) => cmd.label.startsWith(lower));
    const matched = prefixMatches.length > 0
      ? prefixMatches
      : specs.filter((cmd) => matchesSlashFuzzy(cmd, query));

    if (matched.length === 0) return null;
    return {
      triggerStart: 0,
      triggerEnd: caret,
      items: matched.map((spec) => toSlashSuggestion(spec, activeLocale)),
    };
  }

  // 2. `@` mention token anywhere in the draft.
  const mentionMatch = /(?:^|\s)@([^\s@]*)$/.exec(before);
  if (mentionMatch && mentions.length > 0) {
    const query = mentionMatch[1].toLowerCase();
    const triggerStart = before.length - mentionMatch[1].length - 1;
    const items: ComposerSuggestion[] = mentions
      .filter((item) => {
        if (!query) return true;
        const haystack = [item.label, item.description, ...(item.keywords ?? [])].join(" ").toLowerCase();
        return haystack.includes(query);
      })
      .slice(0, 8)
      .map((item) => ({
        id: `mention:${item.id}`,
        kind: "mention",
        category: inferMentionCategory(item),
        label: item.label.startsWith("@") ? item.label : `@${item.label}`,
        insertText: item.insertText,
        description: item.description,
        ...(item.keywords ? { keywords: item.keywords } : {}),
      }));
    if (items.length === 0) return null;
    return { triggerStart, triggerEnd: caret, items };
  }

  return null;
}

function SuggestionIcon({ category }: { category: ComposerSuggestionCategory }) {
  const cls = "h-3.5 w-3.5 shrink-0 text-primary/80";
  switch (category) {
    case "command":
      return <Terminal className={cls} aria-hidden="true" data-icon="command" />;
    case "role":
      return <Users className={cls} aria-hidden="true" data-icon="role" />;
    case "playbook":
      return <BookOpen className={cls} aria-hidden="true" data-icon="playbook" />;
    case "file":
      return <FileCode2 className={cls} aria-hidden="true" data-icon="file" />;
    case "task":
    case "project":
    default:
      return <Folder className={cls} aria-hidden="true" data-icon={category} />;
  }
}

export function ComposerAutocomplete({
  items,
  activeIndex,
  onHover,
  onSelect,
}: {
  items: ComposerSuggestion[];
  activeIndex: number;
  onHover: (index: number) => void;
  onSelect: (item: ComposerSuggestion) => void;
}) {
  const { locale, tx } = useWorkLocale();
  if (items.length === 0) return null;
  return (
    <div
      role="listbox"
      aria-label={tx("输入补全建议", "Autocomplete suggestions")}
      className="mb-1.5 overflow-hidden rounded-xl border border-border bg-card shadow-lg"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/60 bg-muted/25 px-2.5 py-1 text-[11px] text-muted-foreground">
        <span>{tx("快捷补全", "Suggestions")}</span>
        <span className="truncate font-mono text-[10px]">
          {tx("↑↓ 选择 · Tab/Enter 补全 · Esc 关闭", "↑↓ Navigate · Tab/Enter Complete · Esc Close")}
        </span>
      </div>
      <div className="max-h-64 overflow-y-auto p-1">
        {items.map((item, idx) => {
          const active = idx === activeIndex;
          const category: ComposerSuggestionCategory = item.category ?? (item.kind === "slash" ? "command" : "project");
          const builtinCopy = BUILTIN_DESCRIPTION_BY_PAIR.get(`${item.id}:${item.description}`);
          const description = builtinCopy
            ? (locale === "en" ? builtinCopy.en : builtinCopy.zh)
            : item.description;
          return (
            <button
              key={item.id}
              type="button"
              role="option"
              aria-selected={active}
              data-category={category}
              onMouseDown={(e) => {
                e.preventDefault();
                onSelect(item);
              }}
              onMouseEnter={() => onHover(idx)}
              className={cn(
                "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                active ? "bg-primary/12 text-foreground" : "text-foreground/85 hover:bg-accent/70",
              )}
            >
              <SuggestionIcon category={category} />
              <span className="shrink-0 font-mono font-medium">{item.label}</span>
              <span className="min-w-0 flex-1 truncate text-muted-foreground">{description}</span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
