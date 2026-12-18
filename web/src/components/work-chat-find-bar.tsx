import { useCallback, useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { ChevronDown, ChevronUp, Keyboard, Search, X } from "lucide-react";
import { useWorkLocale } from "@/lib/i18n";
import {
  DEFAULT_SHORTCUTS,
  EXTRA_SHORTCUT_HINTS,
  SHORTCUTS_CHANGED_EVENT,
  detectMacPlatform,
  formatBindingForDisplay,
  getEffectiveBindings,
  type ShortcutCategory,
  type ShortcutId,
} from "@/lib/shortcuts-registry";
import { cn } from "@/lib/utils";

const MARK_ATTR = "data-chat-find-match";
const ACTIVE_ATTR = "data-chat-find-active";
const MARK_BASE_CLASS = "rounded-[2px] bg-warning/35 px-0.5 text-foreground";
const MARK_ACTIVE_CLASS = "rounded-[2px] bg-primary/35 px-0.5 text-foreground ring-1 ring-primary/70";
const MAX_MATCHES = 500;

export function clearChatFindHighlights(root: HTMLElement | null): void {
  if (!root) return;
  const marks = root.querySelectorAll<HTMLElement>(`mark[${MARK_ATTR}]`);
  const parents = new Set<Node>();
  for (const mark of marks) {
    const parent = mark.parentNode;
    if (!parent) continue;
    parents.add(parent);
    parent.replaceChild(document.createTextNode(mark.textContent ?? ""), mark);
  }
  for (const parent of parents) {
    if ("normalize" in parent && typeof (parent as Element).normalize === "function") {
      (parent as Element).normalize();
    }
  }
}

function shouldSkipFindNode(node: Node): boolean {
  const parent = node.parentElement;
  if (!parent) return true;
  if (
    parent.closest(
      `[data-work-chat-find-bar], [data-work-split-right], [data-work-split-third], [data-diff-viewer], .xterm, header, textarea, input, select, script, style, noscript, [${MARK_ATTR}]`,
    )
  ) {
    return true;
  }
  return false;
}

export function highlightChatFindMatches(root: HTMLElement | null, query: string): HTMLElement[] {
  clearChatFindHighlights(root);
  const needle = query.trim();
  if (!root || !needle) return [];

  const lowerNeedle = needle.toLowerCase();
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const textNodes: Text[] = [];
  let current = walker.nextNode();
  while (current) {
    if (current.nodeType === Node.TEXT_NODE && current.nodeValue && !shouldSkipFindNode(current)) {
      if (current.nodeValue.toLowerCase().includes(lowerNeedle)) {
        textNodes.push(current as Text);
      }
    }
    current = walker.nextNode();
  }

  const created: HTMLElement[] = [];
  for (const textNode of textNodes) {
    if (created.length >= MAX_MATCHES) break;
    const raw = textNode.nodeValue ?? "";
    const lower = raw.toLowerCase();
    let idx = lower.indexOf(lowerNeedle);
    if (idx === -1) continue;

    const frag = document.createDocumentFragment();
    let lastEnd = 0;
    while (idx !== -1 && created.length < MAX_MATCHES) {
      if (idx > lastEnd) {
        frag.appendChild(document.createTextNode(raw.slice(lastEnd, idx)));
      }
      const mark = document.createElement("mark");
      mark.setAttribute(MARK_ATTR, "");
      mark.className = MARK_BASE_CLASS;
      mark.textContent = raw.slice(idx, idx + needle.length);
      frag.appendChild(mark);
      created.push(mark);
      lastEnd = idx + needle.length;
      idx = lower.indexOf(lowerNeedle, lastEnd);
    }
    if (lastEnd < raw.length) {
      frag.appendChild(document.createTextNode(raw.slice(lastEnd)));
    }
    textNode.parentNode?.replaceChild(frag, textNode);
  }
  return created;
}

export function WorkChatFindBar({
  open,
  containerRef,
  scopeKey,
  focusNonce = 0,
  onClose,
}: {
  open: boolean;
  containerRef: RefObject<HTMLElement | null>;
  scopeKey: string;
  focusNonce?: number;
  onClose: () => void;
}) {
  const { tx } = useWorkLocale();
  const inputRef = useRef<HTMLInputElement>(null);
  const matchesRef = useRef<HTMLElement[]>([]);
  const [query, setQuery] = useState("");
  const [matchCount, setMatchCount] = useState(0);
  const [activeIndex, setActiveIndex] = useState(-1);

  const applyActiveMark = useCallback((index: number) => {
    const marks = matchesRef.current;
    for (let i = 0; i < marks.length; i += 1) {
      const el = marks[i];
      if (i === index) {
        el.setAttribute(ACTIVE_ATTR, "true");
        el.className = MARK_ACTIVE_CLASS;
        if (typeof el.scrollIntoView === "function") {
          el.scrollIntoView({ block: "center", behavior: "smooth" });
        }
      } else {
        el.removeAttribute(ACTIVE_ATTR);
        el.className = MARK_BASE_CLASS;
      }
    }
    setActiveIndex(index);
  }, []);

  const stepMatch = useCallback(
    (delta: 1 | -1) => {
      const total = matchesRef.current.length;
      if (total === 0) return;
      const next = activeIndex < 0
        ? (delta > 0 ? 0 : total - 1)
        : (activeIndex + delta + total) % total;
      applyActiveMark(next);
    },
    [activeIndex, applyActiveMark],
  );

  // Focus & select immediately when opened or re-triggered via Mod+F while already open.
  useEffect(() => {
    if (!open) return;
    inputRef.current?.focus();
    inputRef.current?.select();
  }, [open, focusNonce]);

  // Allow Esc to close the find bar even after clicking inside the transcript,
  // while ignoring IME composition Escapes.
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [open, onClose]);

  // Clear highlights when closed or when conversation scope changes.
  useEffect(() => {
    if (!open) {
      clearChatFindHighlights(containerRef.current);
      matchesRef.current = [];
      setMatchCount(0);
      setActiveIndex(-1);
      return;
    }
    const marks = highlightChatFindMatches(containerRef.current, query);
    matchesRef.current = marks;
    setMatchCount(marks.length);
    if (marks.length > 0) {
      applyActiveMark(0);
    } else {
      setActiveIndex(-1);
    }
    return () => {
      clearChatFindHighlights(containerRef.current);
      matchesRef.current = [];
    };
  }, [open, query, scopeKey, containerRef, applyActiveMark]);

  if (!open) return null;

  const hasQuery = query.trim().length > 0;
  const counterLabel = !hasQuery
    ? ""
    : matchCount === 0
      ? tx("无匹配", "0 / 0")
      : `${activeIndex + 1} / ${matchCount}`;

  return (
    <div
      role="search"
      data-work-chat-find-bar=""
      aria-label={tx("会话内查找", "Find in conversation")}
      className="flex shrink-0 items-center gap-1.5 border-b border-border/80 bg-popover/95 px-3 py-1.5 text-xs shadow-xs"
    >
      <Search className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      <input
        ref={inputRef}
        type="text"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing || e.keyCode === 229) return;
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            onClose();
          } else if (e.key === "Enter") {
            e.preventDefault();
            stepMatch(e.shiftKey ? -1 : 1);
          }
        }}
        placeholder={tx("在当前对话中查找…（Enter 下一个 / Shift+Enter 上一个）", "Find in conversation… (Enter next / Shift+Enter prev)")}
        aria-label={tx("查找对话内容", "Search conversation text")}
        className="h-7 min-w-0 flex-1 rounded-md border border-input bg-background px-2 text-xs text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring"
      />
      {hasQuery && (
        <span
          data-chat-find-count=""
          aria-live="polite"
          className={cn(
            "shrink-0 font-mono text-[11px] tabular-nums",
            matchCount === 0 ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {counterLabel}
        </span>
      )}
      <button
        type="button"
        disabled={matchCount === 0}
        aria-label={tx("上一匹配项", "Previous match")}
        title={tx("上一匹配项 (Shift+Enter)", "Previous match (Shift+Enter)")}
        onClick={() => stepMatch(-1)}
        className="flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-40"
      >
        <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
      <button
        type="button"
        disabled={matchCount === 0}
        aria-label={tx("下一匹配项", "Next match")}
        title={tx("下一匹配项 (Enter)", "Next match (Enter)")}
        onClick={() => stepMatch(1)}
        className="flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-40"
      >
        <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
      <button
        type="button"
        aria-label={tx("关闭查找栏", "Close find bar")}
        title={tx("关闭 (Esc)", "Close (Esc)")}
        onClick={onClose}
        className="flex h-6 w-6 shrink-0 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <X className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}

const CATEGORY_ZH: Record<ShortcutCategory, string> = {
  Navigation: "导航",
  Workbench: "工作台",
  Editor: "编辑器",
};

export function WorkShortcutsHelpDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const isMac = useMemo(() => detectMacPlatform(), []);
  const [bindings, setBindings] = useState<Record<ShortcutId, string>>(() => getEffectiveBindings());
  const closeBtnRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (!open) return;
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setBindings(getEffectiveBindings());
    const focusTimer = window.setTimeout(() => {
      closeBtnRef.current?.focus();
    }, 0);
    const onChanged = () => setBindings(getEffectiveBindings());
    const onKey = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }
    };
    window.addEventListener(SHORTCUTS_CHANGED_EVENT, onChanged);
    window.addEventListener("keydown", onKey, true);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener(SHORTCUTS_CHANGED_EVENT, onChanged);
      window.removeEventListener("keydown", onKey, true);
      const prev = openerRef.current;
      openerRef.current = null;
      if (prev && prev.isConnected) prev.focus();
    };
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={tx("键盘快捷键", "Keyboard shortcuts")}
      data-work-shortcuts-help=""
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
    >
      <div className="flex max-h-[80dvh] w-full max-w-lg flex-col overflow-hidden rounded-xl border border-border bg-popover text-popover-foreground shadow-lg">
        <div className="flex items-center justify-between gap-2 border-b border-border/80 px-4 py-3">
          <div className="flex items-center gap-2">
            <Keyboard className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="text-sm font-semibold">{tx("工作台键盘快捷键", "Workbench Keyboard Shortcuts")}</h2>
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            aria-label={tx("关闭快捷键帮助", "Close shortcuts help")}
            onClick={onClose}
            className="flex h-7 w-7 pointer-coarse:h-11 pointer-coarse:w-11 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto divide-y divide-border/60 px-4 py-2">
          {DEFAULT_SHORTCUTS.map((item) => {
            const label = locale === "zh" ? item.labelZh : item.label;
            const desc = locale === "zh" ? item.descriptionZh : item.description;
            const cat = locale === "zh" ? CATEGORY_ZH[item.category] : item.category;
            return (
              <div key={item.id} className="flex items-center justify-between gap-3 py-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                    <span>{label}</span>
                    <span className="rounded border border-border/70 px-1 py-0 text-[10px] font-normal text-muted-foreground">
                      {cat}
                    </span>
                  </div>
                  <p className="text-[11px] text-muted-foreground">{desc}</p>
                </div>
                <kbd className="shrink-0 rounded border border-border bg-muted px-2 py-0.5 font-mono text-[11px] text-foreground">
                  {formatBindingForDisplay(bindings[item.id], isMac)}
                </kbd>
              </div>
            );
          })}
          {EXTRA_SHORTCUT_HINTS.map((hint) => (
            <div key={hint.id} className="flex items-center justify-between gap-3 py-2">
              <div className="min-w-0">
                <div className="text-xs font-medium text-foreground">
                  {locale === "zh" ? hint.labelZh : hint.label}
                </div>
                <p className="text-[11px] text-muted-foreground">
                  {locale === "zh" ? hint.descriptionZh : hint.description}
                </p>
              </div>
              <kbd className="shrink-0 rounded border border-border bg-muted px-2 py-0.5 font-mono text-[11px] text-foreground">
                {isMac ? hint.bindingMac : hint.bindingOther}
              </kbd>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
