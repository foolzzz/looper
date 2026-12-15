import { Folder, Terminal } from "lucide-react";
import { cn } from "@/lib/utils";

export interface ComposerSuggestion {
  id: string;
  kind: "slash" | "mention";
  label: string;
  insertText: string;
  description: string;
}

export interface ComposerMentionItem {
  id: string;
  label: string;
  insertText: string;
  description: string;
}

const MANAGER_SLASH_COMMANDS: ComposerSuggestion[] = [
  { id: "slash:/new", kind: "slash", label: "/new", insertText: "/new", description: "重置当前会话上下文并开启新对话" },
  { id: "slash:/status", kind: "slash", label: "/status", insertText: "/status", description: "查看智能体当前运行状态卡" },
  { id: "slash:/stop", kind: "slash", label: "/stop", insertText: "/stop", description: "停止当前正在进行的回复" },
];

const TASK_SLASH_COMMANDS: ComposerSuggestion[] = [
  { id: "slash:/stop", kind: "slash", label: "/stop", insertText: "/stop", description: "停止当前任务回合" },
  { id: "slash:/done", kind: "slash", label: "/done", insertText: "/done", description: "将当前任务标记为已完成" },
  { id: "slash:/pause", kind: "slash", label: "/pause", insertText: "/pause", description: "暂停当前任务执行" },
];

/**
 * Compute autocomplete suggestions for `/` slash commands (when typing a non-exact prefix)
 * or `@` mentions (projects / files / tasks).
 */
export function computeComposerSuggestions(
  draft: string,
  caret: number,
  mode: "manager" | "task",
  mentions: ComposerMentionItem[],
): { triggerStart: number; triggerEnd: number; items: ComposerSuggestion[] } | null {
  const before = draft.slice(0, caret);

  // 1. Slash command at the start of the message.
  if (before.startsWith("/") && !/\s/.test(before) && draft.trim() === before) {
    const commands = mode === "task" ? TASK_SLASH_COMMANDS : MANAGER_SLASH_COMMANDS;
    const lower = before.toLowerCase();
    // Do not intercept Enter when user already typed an exact command like `/stop` or `/new`.
    if (commands.some((cmd) => cmd.label === lower)) return null;
    const items = commands.filter((cmd) => cmd.label.startsWith(lower));
    if (items.length === 0) return null;
    return { triggerStart: 0, triggerEnd: caret, items };
  }

  // 2. `@` mention token anywhere in the draft.
  const mentionMatch = /(?:^|\s)@([^\s@]*)$/.exec(before);
  if (mentionMatch && mentions.length > 0) {
    const query = mentionMatch[1].toLowerCase();
    const triggerStart = before.length - mentionMatch[1].length - 1;
    const items: ComposerSuggestion[] = mentions
      .filter((item) => {
        if (!query) return true;
        return `${item.label} ${item.description}`.toLowerCase().includes(query);
      })
      .slice(0, 8)
      .map((item) => ({
        id: `mention:${item.id}`,
        kind: "mention",
        label: `@${item.label}`,
        insertText: item.insertText,
        description: item.description,
      }));
    if (items.length === 0) return null;
    return { triggerStart, triggerEnd: caret, items };
  }

  return null;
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
  if (items.length === 0) return null;
  return (
    <div
      role="listbox"
      aria-label="输入补全建议"
      className="mb-1.5 overflow-hidden rounded-xl border border-border bg-card p-1 shadow-lg"
    >
      {items.map((item, idx) => {
        const active = idx === activeIndex;
        return (
          <button
            key={item.id}
            type="button"
            role="option"
            aria-selected={active}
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
            {item.kind === "slash"
              ? <Terminal className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />
              : <Folder className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />}
            <span className="shrink-0 font-mono font-medium">{item.label}</span>
            <span className="min-w-0 flex-1 truncate text-muted-foreground">{item.description}</span>
          </button>
        );
      })}
    </div>
  );
}
