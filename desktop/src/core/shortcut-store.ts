import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export interface ShortcutConfig {
  quickAskAccelerator: string | null;
  enabled: boolean;
}

export interface ShortcutPreset {
  id: string;
  accelerator: string;
  labelZh: string;
  labelEn: string;
}

export type AcceleratorValidationErrorCode =
  | "empty"
  | "missing_modifier"
  | "shift_only_modifier"
  | "missing_key"
  | "multiple_keys"
  | "duplicate_modifier"
  | "invalid_token";

export interface AcceleratorValidationResult {
  valid: boolean;
  normalized: string | null;
  errorCode?: AcceleratorValidationErrorCode;
  error?: string;
  errorZh?: string;
  errorEn?: string;
}

export const DEFAULT_QUICK_ASK_ACCELERATOR = "Alt+Space";
export const DEFAULT_WORKBENCH_ACCELERATOR = "CommandOrControl+Shift+L";

export const DEFAULT_SHORTCUT_CONFIG: Readonly<ShortcutConfig> = Object.freeze({
  quickAskAccelerator: DEFAULT_QUICK_ASK_ACCELERATOR,
  enabled: true,
});

export const SHORTCUT_PRESETS: ReadonlyArray<ShortcutPreset> = Object.freeze([
  {
    id: "alt-space",
    accelerator: "Alt+Space",
    labelZh: "默认快捷键",
    labelEn: "Default",
  },
  {
    id: "cmd-shift-l",
    accelerator: "CommandOrControl+Shift+L",
    labelZh: "快速切换组合",
    labelEn: "Quick Toggle Combo",
  },
  {
    id: "cmd-shift-space",
    accelerator: "CommandOrControl+Shift+Space",
    labelZh: "聚焦唤醒组合",
    labelEn: "Spotlight-style Combo",
  },
  {
    id: "alt-shift-space",
    accelerator: "Alt+Shift+Space",
    labelZh: "备用组合",
    labelEn: "Alternate Combo",
  },
]);

type CanonicalModifier =
  | "CommandOrControl"
  | "Command"
  | "Control"
  | "Alt"
  | "AltGr"
  | "Shift"
  | "Super";

const MODIFIER_ORDER: readonly CanonicalModifier[] = [
  "CommandOrControl",
  "Command",
  "Control",
  "Alt",
  "AltGr",
  "Shift",
  "Super",
];

const MODIFIER_ALIASES: Readonly<Record<string, CanonicalModifier>> = {
  commandorcontrol: "CommandOrControl",
  cmdorctrl: "CommandOrControl",
  command: "Command",
  cmd: "Command",
  control: "Control",
  ctrl: "Control",
  alt: "Alt",
  option: "Alt",
  opt: "Alt",
  altgr: "AltGr",
  shift: "Shift",
  super: "Super",
  meta: "Super",
};

const NAMED_KEYS: Readonly<Record<string, string>> = {
  space: "Space",
  spacebar: "Space",
  tab: "Tab",
  backspace: "Backspace",
  delete: "Delete",
  del: "Delete",
  insert: "Insert",
  ins: "Insert",
  return: "Return",
  enter: "Return",
  up: "Up",
  arrowup: "Up",
  down: "Down",
  arrowdown: "Down",
  left: "Left",
  arrowleft: "Left",
  right: "Right",
  arrowright: "Right",
  home: "Home",
  end: "End",
  pageup: "PageUp",
  pagedown: "PageDown",
  escape: "Escape",
  esc: "Escape",
  plus: "Plus",
  minus: "-",
  equal: "=",
  slash: "/",
  backslash: "\\",
  comma: ",",
  period: ".",
  semicolon: ";",
  quote: "'",
  backquote: "`",
  bracketleft: "[",
  bracketright: "]",
};

const ALLOWED_PUNCTUATION_KEYS = new Set([
  "-",
  "=",
  "[",
  "]",
  "\\",
  ";",
  "'",
  ",",
  ".",
  "/",
  "`",
  "~",
  "!",
  "@",
  "#",
  "$",
  "%",
  "^",
  "&",
  "*",
  "(",
  ")",
  "_",
  "{",
  "}",
  "|",
  ":",
  '"',
  "<",
  ">",
  "?",
]);

function splitAcceleratorTokens(raw: string): string[] | null {
  const trimmed = raw.trim();
  if (!trimmed) return [];

  // Support trailing "++" meaning "+Plus" (e.g. "CommandOrControl++").
  let work = trimmed;
  let trailingPlus = false;
  if (work.endsWith("++")) {
    work = work.slice(0, -2);
    trailingPlus = true;
    if (!work || work.endsWith("+")) {
      return null;
    }
  }

  const parts = work.split("+").map((p) => p.trim());
  if (parts.some((p) => p.length === 0)) {
    return null;
  }
  if (trailingPlus) {
    parts.push("Plus");
  }
  return parts;
}

function normalizeMainKeyToken(token: string): string | null {
  if (/^[a-zA-Z]$/.test(token)) {
    return token.toUpperCase();
  }
  if (/^[0-9]$/.test(token)) {
    return token;
  }
  const fnMatch = /^[fF]([1-9]|1[0-9]|2[0-4])$/.exec(token);
  if (fnMatch) {
    return `F${fnMatch[1]}`;
  }
  const lower = token.toLowerCase();
  if (NAMED_KEYS[lower]) {
    return NAMED_KEYS[lower];
  }
  if (token.length === 1 && ALLOWED_PUNCTUATION_KEYS.has(token)) {
    return token;
  }
  return null;
}

function isFunctionKey(key: string): boolean {
  return /^F([1-9]|1[0-9]|2[0-4])$/.test(key);
}

/**
 * Validate and normalize an Electron global shortcut accelerator string.
 * Rejects bare keys and Shift-only non-function keys to prevent hijacking normal typing.
 */
export function validateAccelerator(raw: unknown): AcceleratorValidationResult {
  if (typeof raw !== "string" || raw.trim().length === 0) {
    return {
      valid: false,
      normalized: null,
      errorCode: "empty",
      error: "Shortcut cannot be empty.",
      errorZh: "快捷键不能为空。",
      errorEn: "Shortcut cannot be empty.",
    };
  }

  const tokens = splitAcceleratorTokens(raw);
  if (!tokens || tokens.length === 0) {
    return {
      valid: false,
      normalized: null,
      errorCode: "invalid_token",
      error: `Invalid shortcut syntax: "${raw}".`,
      errorZh: `快捷键格式无效：「${raw}」。`,
      errorEn: `Invalid shortcut syntax: "${raw}".`,
    };
  }

  const modifiers = new Set<CanonicalModifier>();
  const keys: string[] = [];

  for (const token of tokens) {
    const mod = MODIFIER_ALIASES[token.toLowerCase()];
    if (mod) {
      if (modifiers.has(mod)) {
        return {
          valid: false,
          normalized: null,
          errorCode: "duplicate_modifier",
          error: `Duplicate modifier "${mod}" in shortcut.`,
          errorZh: `快捷键包含重复修饰键「${mod}」。`,
          errorEn: `Duplicate modifier "${mod}" in shortcut.`,
        };
      }
      modifiers.add(mod);
      continue;
    }

    const normalizedKey = normalizeMainKeyToken(token);
    if (!normalizedKey) {
      return {
        valid: false,
        normalized: null,
        errorCode: "invalid_token",
        error: `Unsupported key "${token}" in shortcut.`,
        errorZh: `不支持的按键「${token}」。`,
        errorEn: `Unsupported key "${token}" in shortcut.`,
      };
    }
    keys.push(normalizedKey);
  }

  if (keys.length === 0) {
    return {
      valid: false,
      normalized: null,
      errorCode: "missing_key",
      error: "Shortcut must include a non-modifier key (e.g. Space, L, K).",
      errorZh: "快捷键必须包含一个主键（例如 Space、L、K）。",
      errorEn: "Shortcut must include a non-modifier key (e.g. Space, L, K).",
    };
  }

  if (keys.length > 1) {
    return {
      valid: false,
      normalized: null,
      errorCode: "multiple_keys",
      error: "Shortcut can only contain one main key.",
      errorZh: "快捷键只能包含一个主键。",
      errorEn: "Shortcut can only contain one main key.",
    };
  }

  if (modifiers.size === 0) {
    return {
      valid: false,
      normalized: null,
      errorCode: "missing_modifier",
      error: "Global shortcut must include at least one modifier (e.g. Alt, CommandOrControl).",
      errorZh: "全局快捷键必须包含至少一个修饰键（如 Option/Alt、Command/Ctrl）。",
      errorEn: "Global shortcut must include at least one modifier (e.g. Alt, CommandOrControl).",
    };
  }

  const mainKey = keys[0];
  const hasPrimaryModifier = [...modifiers].some((m) => m !== "Shift");
  if (!hasPrimaryModifier && !isFunctionKey(mainKey)) {
    return {
      valid: false,
      normalized: null,
      errorCode: "shift_only_modifier",
      error: "Use Command/Ctrl or Option/Alt with Shift so normal typing is not intercepted.",
      errorZh: "请搭配 Command/Ctrl 或 Option/Alt 修饰键，避免仅 Shift 拦截正常输入。",
      errorEn: "Use Command/Ctrl or Option/Alt with Shift so normal typing is not intercepted.",
    };
  }

  const orderedModifiers = MODIFIER_ORDER.filter((m) => modifiers.has(m));
  return {
    valid: true,
    normalized: [...orderedModifiers, mainKey].join("+"),
  };
}

export function normalizeAccelerator(raw: unknown): string | null {
  const result = validateAccelerator(raw);
  return result.valid ? result.normalized : null;
}

const MAC_KEY_SYMBOLS: Readonly<Record<string, string>> = {
  Space: "Space",
  Up: "↑",
  Down: "↓",
  Left: "←",
  Right: "→",
  Escape: "Esc",
  Return: "↩",
  Backspace: "⌫",
  Delete: "⌦",
  Tab: "⇥",
  Plus: "+",
};

/**
 * Format an Electron accelerator string into a compact platform badge.
 * Examples:
 * - macOS: "Alt+Space" -> "⌥Space", "CommandOrControl+Shift+L" -> "⌘⇧L"
 * - Windows/Linux: "Alt+Space" -> "Alt+Space", "CommandOrControl+Shift+L" -> "Ctrl+Shift+L"
 */
export function formatAcceleratorForDisplay(
  accelerator: string | null | undefined,
  platform: NodeJS.Platform = process.platform,
): string {
  if (!accelerator) return "";
  const normalized = normalizeAccelerator(accelerator) ?? accelerator.trim();
  if (!normalized) return "";

  const tokens = splitAcceleratorTokens(normalized);
  if (!tokens || tokens.length === 0) return normalized;

  if (platform === "darwin") {
    return tokens
      .map((token) => {
        switch (token) {
          case "CommandOrControl":
          case "Command":
          case "Super":
            return "⌘";
          case "Control":
            return "⌃";
          case "Alt":
          case "AltGr":
            return "⌥";
          case "Shift":
            return "⇧";
          default:
            return MAC_KEY_SYMBOLS[token] ?? token;
        }
      })
      .join("");
  }

  return tokens
    .map((token) => {
      switch (token) {
        case "CommandOrControl":
        case "Control":
          return "Ctrl";
        case "Command":
        case "Super":
          return platform === "win32" ? "Win" : "Super";
        case "Alt":
          return "Alt";
        case "AltGr":
          return "AltGr";
        case "Shift":
          return "Shift";
        case "Plus":
          return "+";
        default:
          return token;
      }
    })
    .join("+");
}

/**
 * Format an Electron accelerator string into a human-readable tooltip label.
 * Examples:
 * - macOS: "Alt+Space" -> "Option+Space", "CommandOrControl+Shift+L" -> "Cmd+Shift+L"
 * - Windows/Linux: "Alt+Space" -> "Alt+Space", "CommandOrControl+Shift+L" -> "Ctrl+Shift+L"
 */
export function formatAcceleratorReadable(
  accelerator: string | null | undefined,
  platform: NodeJS.Platform = process.platform,
): string {
  if (!accelerator) return "";
  const normalized = normalizeAccelerator(accelerator) ?? accelerator.trim();
  if (!normalized) return "";

  const tokens = splitAcceleratorTokens(normalized);
  if (!tokens || tokens.length === 0) return normalized;

  return tokens
    .map((token) => {
      if (platform === "darwin") {
        switch (token) {
          case "CommandOrControl":
          case "Command":
          case "Super":
            return "Cmd";
          case "Control":
            return "Ctrl";
          case "Alt":
          case "AltGr":
            return "Option";
          case "Shift":
            return "Shift";
          case "Plus":
            return "+";
          default:
            return token;
        }
      }
      switch (token) {
        case "CommandOrControl":
        case "Control":
          return "Ctrl";
        case "Command":
        case "Super":
          return platform === "win32" ? "Win" : "Super";
        case "Alt":
          return "Alt";
        case "AltGr":
          return "AltGr";
        case "Shift":
          return "Shift";
        case "Plus":
          return "+";
        default:
          return token;
      }
    })
    .join("+");
}

function sanitizeShortcutConfig(raw: unknown): ShortcutConfig {
  if (!raw || typeof raw !== "object") {
    return { ...DEFAULT_SHORTCUT_CONFIG };
  }
  const obj = raw as {
    quickAskAccelerator?: unknown;
    enabled?: unknown;
  };
  const enabled = typeof obj.enabled === "boolean" ? obj.enabled : true;

  if (obj.quickAskAccelerator === null) {
    return enabled
      ? { ...DEFAULT_SHORTCUT_CONFIG }
      : { quickAskAccelerator: null, enabled: false };
  }

  if (typeof obj.quickAskAccelerator === "string") {
    const normalized = normalizeAccelerator(obj.quickAskAccelerator);
    if (normalized) {
      return { quickAskAccelerator: normalized, enabled };
    }
    return enabled
      ? { ...DEFAULT_SHORTCUT_CONFIG }
      : { quickAskAccelerator: null, enabled: false };
  }

  return enabled
    ? { ...DEFAULT_SHORTCUT_CONFIG }
    : { quickAskAccelerator: DEFAULT_QUICK_ASK_ACCELERATOR, enabled: false };
}

export function loadShortcutConfig(filePath: string): ShortcutConfig {
  try {
    const raw = JSON.parse(fs.readFileSync(filePath, "utf8")) as unknown;
    return sanitizeShortcutConfig(raw);
  } catch {
    return { ...DEFAULT_SHORTCUT_CONFIG };
  }
}

export function saveShortcutConfig(filePath: string, config: ShortcutConfig): ShortcutConfig {
  const payload = sanitizeShortcutConfig(config);
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmpPath = `${filePath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  fs.writeFileSync(tmpPath, JSON.stringify(payload, null, 2) + "\n", { mode: 0o600 });
  fs.renameSync(tmpPath, filePath);
  return payload;
}

export class ShortcutStore {
  private readonly filePath: string;
  private cached: ShortcutConfig;

  constructor(filePath: string) {
    this.filePath = filePath;
    this.cached = loadShortcutConfig(filePath);
  }

  get(): ShortcutConfig {
    return { ...this.cached };
  }

  reload(): ShortcutConfig {
    this.cached = loadShortcutConfig(this.filePath);
    return this.get();
  }

  save(config: ShortcutConfig): ShortcutConfig {
    this.cached = saveShortcutConfig(this.filePath, config);
    return this.get();
  }

  reset(): ShortcutConfig {
    return this.save({ ...DEFAULT_SHORTCUT_CONFIG });
  }
}
