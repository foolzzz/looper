/**
 * Central keyboard shortcut registry, localStorage override persistence,
 * keystroke normalization, and conflict detection for the Workbench.
 */

export type ShortcutId =
  | "command_palette"
  | "terminal_drawer"
  | "split_pane"
  | "save_file"
  | "pop_out_window"
  | "quick_ask"
  | "prev_work_item"
  | "next_work_item"
  | "history_back"
  | "history_forward"
  | "find_in_chat"
  | "shortcuts_help"
  | "toggle_live_diff";

export type ShortcutCategory = "Navigation" | "Workbench" | "Editor";

export interface ShortcutDefinition {
  id: ShortcutId;
  label: string;
  labelZh: string;
  description: string;
  descriptionZh: string;
  category: ShortcutCategory;
  defaultBinding: string;
}

export interface ShortcutConflict {
  binding: string;
  ids: ShortcutId[];
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export const SHORTCUTS_STORAGE_KEY = "looper.shortcuts.v1";
export const SHORTCUTS_CHANGED_EVENT = "looper:shortcuts-changed";

export const DEFAULT_SHORTCUTS: readonly ShortcutDefinition[] = [
  {
    id: "command_palette",
    label: "Command Palette",
    labelZh: "命令面板",
    description: "Open quick switcher for tasks, sessions, navigation, and themes.",
    descriptionZh: "打开任务、会话、页面导航与主题的快速切换面板。",
    category: "Navigation",
    defaultBinding: "Mod+K",
  },
  {
    id: "terminal_drawer",
    label: "Terminal Drawer",
    labelZh: "终端抽屉",
    description: "Toggle the Workbench bottom terminal drawer.",
    descriptionZh: "切换工作台底部的终端抽屉。",
    category: "Workbench",
    defaultBinding: "Mod+J",
  },
  {
    id: "split_pane",
    label: "Split Pane",
    labelZh: "分屏预览",
    description: "Toggle split-pane workspace preview alongside the active view.",
    descriptionZh: "在当前视图旁切换分屏工作区预览。",
    category: "Workbench",
    defaultBinding: "Mod+\\",
  },
  {
    id: "save_file",
    label: "Save File",
    labelZh: "保存文件",
    description: "Save the active file or form changes in the current pane.",
    descriptionZh: "保存当前面板中的活动文件或表单改动。",
    category: "Editor",
    defaultBinding: "Mod+S",
  },
  {
    id: "pop_out_window",
    label: "Pop Out Window",
    labelZh: "弹出独立窗口",
    description: "Open the current task or conversation in a detached window.",
    descriptionZh: "在独立窗口中打开当前任务或对话。",
    category: "Workbench",
    defaultBinding: "Mod+Shift+N",
  },
  {
    id: "quick_ask",
    label: "Quick Ask",
    labelZh: "快速提问",
    description: "Focus or summon the quick ask prompt for the active Manager.",
    descriptionZh: "聚焦或唤起当前管家的快速提问输入框。",
    category: "Navigation",
    defaultBinding: "Option+Space",
  },
  {
    id: "prev_work_item",
    label: "Previous Task / Session",
    labelZh: "上一个任务/会话",
    description: "Switch to the previous visible task or session in the Work list.",
    descriptionZh: "切换到工作台列表中的上一个可见任务或会话。",
    category: "Navigation",
    defaultBinding: "Mod+Shift+ArrowUp",
  },
  {
    id: "next_work_item",
    label: "Next Task / Session",
    labelZh: "下一个任务/会话",
    description: "Switch to the next visible task or session in the Work list.",
    descriptionZh: "切换到工作台列表中的下一个可见任务或会话。",
    category: "Navigation",
    defaultBinding: "Mod+Shift+ArrowDown",
  },
  {
    id: "history_back",
    label: "History Back",
    labelZh: "返回上一访问项",
    description: "Navigate backward through recently visited tasks and sessions.",
    descriptionZh: "后退到最近访问过的上一个任务或会话（也支持鼠标后退侧键）。",
    category: "Navigation",
    defaultBinding: "Mod+[",
  },
  {
    id: "history_forward",
    label: "History Forward",
    labelZh: "前进下一访问项",
    description: "Navigate forward through recently visited tasks and sessions.",
    descriptionZh: "前进到最近访问过的下一个任务或会话（也支持鼠标前进侧键）。",
    category: "Navigation",
    defaultBinding: "Mod+]",
  },
  {
    id: "find_in_chat",
    label: "Find in Conversation",
    labelZh: "会话内查找",
    description: "Open incremental search inside the active conversation.",
    descriptionZh: "在当前对话视图中打开增量查找高亮栏（Enter / Shift+Enter 跳转）。",
    category: "Navigation",
    defaultBinding: "Mod+F",
  },
  {
    id: "shortcuts_help",
    label: "Keyboard Shortcuts Help",
    labelZh: "快捷键帮助",
    description: "Show the Workbench keyboard shortcuts reference overlay.",
    descriptionZh: "打开工作台快捷键速查弹层。",
    category: "Workbench",
    defaultBinding: "Mod+/",
  },
  {
    id: "toggle_live_diff",
    label: "Toggle Live Diff",
    labelZh: "切换 Live Diff",
    description: "Toggle or focus the active Worktree Live Diff pane.",
    descriptionZh: "切换或聚焦当前 Worktree 的 Live Diff 审阅面板。",
    category: "Workbench",
    defaultBinding: "Mod+Shift+D",
  },
] as const;

export const EXTRA_SHORTCUT_HINTS = [
  {
    id: "quick_jump_top_9",
    bindingMac: "⌘1–9",
    bindingOther: "Ctrl+1–9",
    label: "Jump to Item 1–9 (Desktop)",
    labelZh: "直达前 9 个列表项（桌面端）",
    description: "Jump directly to the top 9 visible tasks or sessions in the Work list (Looper Desktop only).",
    descriptionZh: "直接跳转到工作台列表中前 9 个可见任务或会话（仅 Looper 桌面端生效，避免冲突浏览器标签快捷键）。",
  },
  {
    id: "workbench_four_panes",
    bindingMac: "⌘1–4",
    bindingOther: "Ctrl+1–4",
    label: "Focus 4-Pane Workbench (Desktop)",
    labelZh: "切换四分屏面板（桌面端）",
    description: "Focus Chat (1), Live Diff (2), Terminal (3), or Embedded Browser (4) in the active Worktree.",
    descriptionZh: "在当前 Worktree 中快速聚焦对话 (1)、Live Diff (2)、终端 (3) 或内置浏览器 (4)。",
  },
] as const;

export const DEFAULT_BINDINGS: Readonly<Record<ShortcutId, string>> = Object.freeze(
  Object.fromEntries(DEFAULT_SHORTCUTS.map((item) => [item.id, item.defaultBinding])) as Record<ShortcutId, string>,
);

const SHORTCUT_ID_SET = new Set<string>(DEFAULT_SHORTCUTS.map((item) => item.id));

const MODIFIER_ORDER = ["Mod", "Ctrl", "Option", "Shift"] as const;
type ModifierToken = (typeof MODIFIER_ORDER)[number];

const MODIFIER_ALIASES: Record<string, ModifierToken> = {
  mod: "Mod",
  cmd: "Mod",
  command: "Mod",
  meta: "Mod",
  "⌘": "Mod",
  ctrl: "Ctrl",
  control: "Ctrl",
  "⌃": "Ctrl",
  option: "Option",
  opt: "Option",
  alt: "Option",
  "⌥": "Option",
  shift: "Shift",
  "⇧": "Shift",
};

const KEY_ALIASES: Record<string, string> = {
  " ": "Space",
  space: "Space",
  spacebar: "Space",
  esc: "Escape",
  escape: "Escape",
  return: "Enter",
  enter: "Enter",
  tab: "Tab",
  backspace: "Backspace",
  delete: "Delete",
  del: "Delete",
  arrowup: "ArrowUp",
  up: "ArrowUp",
  arrowdown: "ArrowDown",
  down: "ArrowDown",
  arrowleft: "ArrowLeft",
  left: "ArrowLeft",
  arrowright: "ArrowRight",
  right: "ArrowRight",
  backslash: "\\",
  "\\": "\\",
  slash: "/",
  "/": "/",
  bracketleft: "[",
  "[": "[",
  bracketright: "]",
  "]": "]",
  comma: ",",
  ",": ",",
  period: ".",
  ".": ".",
};

export function isShortcutId(value: string): value is ShortcutId {
  return SHORTCUT_ID_SET.has(value);
}

/**
 * Normalize a shortcut chord into canonical modifier order (``Mod+Ctrl+Option+Shift+<Key>``).
 * Returns an empty string if the input has no valid primary key.
 */
export function normalizeBinding(raw: string): string {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed) return "";

  const parts = trimmed
    .split("+")
    .map((part) => part.trim())
    .filter(Boolean);
  if (parts.length === 0) return "";

  const modifiers = new Set<ModifierToken>();
  let primaryKey = "";

  for (const part of parts) {
    const lower = part.toLowerCase();
    const mod = MODIFIER_ALIASES[lower];
    if (mod) {
      modifiers.add(mod);
      continue;
    }
    if (primaryKey) {
      // More than one non-modifier key is invalid.
      return "";
    }
    if (KEY_ALIASES[lower]) {
      primaryKey = KEY_ALIASES[lower];
    } else if (part.length === 1) {
      primaryKey = part.toUpperCase();
    } else if (/^f([1-9]|1[0-2])$/i.test(part)) {
      primaryKey = part.toUpperCase();
    } else {
      primaryKey = part;
    }
  }

  if (!primaryKey) return "";
  const orderedMods = MODIFIER_ORDER.filter((mod) => modifiers.has(mod));
  return [...orderedMods, primaryKey].join("+");
}

function defaultStorage(): StorageLike | null {
  try {
    return typeof window !== "undefined" && window.localStorage ? window.localStorage : null;
  } catch {
    return null;
  }
}

export function loadShortcutOverrides(storage: StorageLike | null = defaultStorage()): Partial<Record<ShortcutId, string>> {
  if (!storage) return {};
  try {
    const raw = storage.getItem(SHORTCUTS_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const result: Partial<Record<ShortcutId, string>> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (!isShortcutId(key) || typeof value !== "string") continue;
      const normalized = normalizeBinding(value);
      if (normalized && normalized !== DEFAULT_BINDINGS[key]) {
        result[key] = normalized;
      }
    }
    return result;
  } catch {
    return {};
  }
}

function persistShortcutOverrides(
  overrides: Partial<Record<ShortcutId, string>>,
  storage: StorageLike | null = defaultStorage(),
): void {
  if (!storage) return;
  const cleaned: Partial<Record<ShortcutId, string>> = {};
  for (const item of DEFAULT_SHORTCUTS) {
    const candidate = overrides[item.id];
    if (!candidate) continue;
    const normalized = normalizeBinding(candidate);
    if (normalized && normalized !== item.defaultBinding) {
      cleaned[item.id] = normalized;
    }
  }
  try {
    if (Object.keys(cleaned).length === 0) {
      storage.removeItem(SHORTCUTS_STORAGE_KEY);
    } else {
      storage.setItem(SHORTCUTS_STORAGE_KEY, JSON.stringify(cleaned));
    }
  } catch {
    // Ignore quota or storage restriction errors cleanly.
  }
  if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
    window.dispatchEvent(new CustomEvent(SHORTCUTS_CHANGED_EVENT));
  }
}

export function getEffectiveBindings(
  overrides?: Partial<Record<ShortcutId, string>>,
  storage: StorageLike | null = defaultStorage(),
): Record<ShortcutId, string> {
  const source = overrides ?? loadShortcutOverrides(storage);
  const merged: Record<ShortcutId, string> = { ...DEFAULT_BINDINGS };
  for (const item of DEFAULT_SHORTCUTS) {
    const candidate = source[item.id];
    if (typeof candidate === "string") {
      const normalized = normalizeBinding(candidate);
      if (normalized) {
        merged[item.id] = normalized;
      }
    }
  }
  return merged;
}

export function saveShortcutOverride(
  id: ShortcutId,
  binding: string,
  storage: StorageLike | null = defaultStorage(),
): Record<ShortcutId, string> {
  const normalized = normalizeBinding(binding);
  const current = loadShortcutOverrides(storage);
  if (!normalized || normalized === DEFAULT_BINDINGS[id]) {
    delete current[id];
  } else {
    current[id] = normalized;
  }
  persistShortcutOverrides(current, storage);
  return getEffectiveBindings(current, storage);
}

export function resetShortcutBinding(
  id: ShortcutId,
  storage: StorageLike | null = defaultStorage(),
): Record<ShortcutId, string> {
  const current = loadShortcutOverrides(storage);
  delete current[id];
  persistShortcutOverrides(current, storage);
  return getEffectiveBindings(current, storage);
}

export function resetAllShortcutBindings(
  storage: StorageLike | null = defaultStorage(),
): Record<ShortcutId, string> {
  persistShortcutOverrides({}, storage);
  return { ...DEFAULT_BINDINGS };
}

/**
 * Detect collisions where two or more shortcut IDs resolve to the same normalized chord.
 */
export function detectShortcutConflicts(
  bindings: Partial<Record<ShortcutId, string>>,
): ShortcutConflict[] {
  const byBinding = new Map<string, ShortcutId[]>();
  for (const item of DEFAULT_SHORTCUTS) {
    const raw = bindings[item.id];
    if (typeof raw !== "string") continue;
    const normalized = normalizeBinding(raw);
    if (!normalized) continue;
    const bucket = byBinding.get(normalized);
    if (bucket) {
      bucket.push(item.id);
    } else {
      byBinding.set(normalized, [item.id]);
    }
  }

  const conflicts: ShortcutConflict[] = [];
  for (const [binding, ids] of byBinding.entries()) {
    if (ids.length > 1) {
      conflicts.push({ binding, ids });
    }
  }
  return conflicts;
}

const IGNORED_MODIFIER_KEYS = new Set(["Meta", "Control", "Alt", "Shift", "OS", "AltGraph"]);

/**
 * Convert a live KeyboardEvent into a canonical shortcut binding string,
 * or ``null`` when only modifier keys were pressed.
 */
export function bindingFromKeyboardEvent(
  event: Pick<KeyboardEvent, "key" | "code" | "metaKey" | "ctrlKey" | "altKey" | "shiftKey">,
  isMac = detectMacPlatform(),
): string | null {
  if (IGNORED_MODIFIER_KEYS.has(event.key)) return null;

  const mods: ModifierToken[] = [];
  if (isMac ? event.metaKey : event.ctrlKey) {
    mods.push("Mod");
  }
  if (isMac && event.ctrlKey) {
    mods.push("Ctrl");
  }
  if (event.altKey) {
    mods.push("Option");
  }
  if (event.shiftKey) {
    mods.push("Shift");
  }

  let keyToken = event.key;
  if (event.code === "Space" || keyToken === " ") {
    keyToken = "Space";
  } else if (event.code === "Backslash") {
    keyToken = "\\";
  } else if (event.code === "Slash") {
    keyToken = "/";
  } else if (event.code === "BracketLeft") {
    keyToken = "[";
  } else if (event.code === "BracketRight") {
    keyToken = "]";
  } else if (event.code && /^Key([A-Z])$/.test(event.code)) {
    // Use physical key letter so Option+letter on macOS still captures the Latin key.
    keyToken = event.code.slice(3);
  } else if (event.code && /^Digit([0-9])$/.test(event.code)) {
    keyToken = event.code.slice(5);
  }

  const normalized = normalizeBinding([...mods, keyToken].join("+"));
  return normalized || null;
}

export function matchesShortcutEvent(
  event: Pick<KeyboardEvent, "key" | "code" | "metaKey" | "ctrlKey" | "altKey" | "shiftKey">,
  binding: string,
  isMac = detectMacPlatform(),
): boolean {
  const target = normalizeBinding(binding);
  if (!target) return false;
  const actual = bindingFromKeyboardEvent(event, isMac);
  return actual === target;
}

export function detectMacPlatform(): boolean {
  if (typeof navigator === "undefined") return false;
  const platform = navigator.platform || navigator.userAgent || "";
  return /mac|iphone|ipad|ipod/i.test(platform);
}

export function formatBindingForDisplay(binding: string, isMac = detectMacPlatform()): string {
  const normalized = normalizeBinding(binding);
  if (!normalized) return "";
  const parts = normalized.split("+");
  if (isMac) {
    return parts
      .map((part) => {
        if (part === "Mod") return "⌘";
        if (part === "Ctrl") return "⌃";
        if (part === "Option") return "⌥";
        if (part === "Shift") return "⇧";
        if (part === "ArrowUp") return "↑";
        if (part === "ArrowDown") return "↓";
        if (part === "ArrowLeft") return "←";
        if (part === "ArrowRight") return "→";
        return part;
      })
      .join("");
  }
  return parts
    .map((part) => {
      if (part === "Mod") return "Ctrl";
      if (part === "Option") return "Alt";
      if (part === "ArrowUp") return "Up";
      if (part === "ArrowDown") return "Down";
      if (part === "ArrowLeft") return "Left";
      if (part === "ArrowRight") return "Right";
      return part;
    })
    .join("+");
}
