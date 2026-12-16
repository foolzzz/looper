import { execFile as nodeExecFile } from "node:child_process";

export const MAX_CLIPBOARD_TEXT_CHARS = 4000;
export const DEFAULT_FRONTMOST_TIMEOUT_MS = 800;
export const TRUNCATION_INDICATOR = "\n… [truncated]";

export type ContextSnapLocale = "zh" | "en";

export interface FrontmostAppSnapshot {
  appName: string | null;
  windowTitle: string | null;
}

export interface ClipboardImageSnapshot {
  width: number;
  height: number;
  format?: string;
}

export interface ContextSnapPayload {
  capturedAt: string;
  frontmostApp: string | null;
  windowTitle: string | null;
  clipboardText: string | null;
  clipboardTruncated: boolean;
  clipboardChars: number;
  hasClipboardImage: boolean;
  clipboardImageSummary: string | null;
}

export interface ContextSnapSelection {
  includeApp: boolean;
  includeClipboardText: boolean;
  includeClipboardImage: boolean;
}

export interface ExecFileHandle {
  kill?: (signal?: NodeJS.Signals | number) => boolean | void;
}

export type ExecFileWithOutput = (
  file: string,
  args: readonly string[],
  options: { timeout: number; maxBuffer: number },
  callback: (error: Error | null, stdout: string, stderr: string) => void,
) => ExecFileHandle | void;

export interface ReadMacFrontmostAppOptions {
  platform?: NodeJS.Platform;
  timeoutMs?: number;
  execFileFn?: ExecFileWithOutput;
}

export interface CaptureContextSnapOptions {
  readFrontmostApp?: () => Promise<FrontmostAppSnapshot | null> | FrontmostAppSnapshot | null;
  readClipboardText?: () => Promise<string | null> | string | null;
  readClipboardImage?: () => Promise<ClipboardImageSnapshot | null> | ClipboardImageSnapshot | null;
  maxClipboardChars?: number;
  now?: () => Date;
  platform?: NodeJS.Platform;
  frontmostTimeoutMs?: number;
}

const SELF_APP_NAMES = new Set(["looper", "looper desktop", "electron"]);

const BEARER_PROSE_ALLOWLIST = new Set([
  "token",
  "tokens",
  "auth",
  "authentication",
  "authorization",
  "header",
  "headers",
  "scheme",
  "prefix",
  "format",
  "value",
  "string",
  "credential",
  "credentials",
]);

const MAC_FRONTMOST_APPLESCRIPT = [
  'tell application "System Events"',
  "  set frontProc to first application process whose frontmost is true",
  "  set appName to name of frontProc",
  '  set winTitle to ""',
  "  try",
  "    set winTitle to name of front window of frontProc",
  "  end try",
  "  return appName & linefeed & winTitle",
  "end tell",
].join("\n");

export function isSelfAppName(appName: string | null | undefined): boolean {
  if (!appName || typeof appName !== "string") return false;
  return SELF_APP_NAMES.has(appName.trim().toLowerCase());
}

/**
 * Redact common credential/token patterns before injecting clipboard text or
 * window titles into a prompt, while preserving normal code snippets and stack
 * traces intact. Idempotent on already-redacted input.
 */
export function redactSensitiveText(raw: string): string {
  if (!raw || typeof raw !== "string") return "";

  let text = raw;

  // 1. PEM private key blocks
  text = text.replace(
    /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g,
    "[REDACTED PRIVATE KEY]",
  );

  // 2. HTTP Bearer tokens on the same line (preserve prose like "Bearer token" / "Bearer authentication")
  text = text.replace(
    /(\bBearer[ \t]+)([A-Za-z0-9\-._~+/=]{6,})/gi,
    (fullMatch: string, prefix: string, token: string) => {
      if (BEARER_PROSE_ALLOWLIST.has(token.toLowerCase())) {
        return fullMatch;
      }
      return `${prefix}[REDACTED]`;
    },
  );

  // 3. Compact three-segment JWTs (header.payload.signature)
  text = text.replace(
    /\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g,
    "[REDACTED]",
  );

  // 4. sk-... and sk_live_/sk_test_ API keys (OpenAI / Anthropic / Stripe style)
  text = text.replace(/\bsk_(?:live|test)_[A-Za-z0-9]{10,}\b/g, "[REDACTED]");
  text = text.replace(
    /\bsk-(?:(?:proj|ant|live|test)-[A-Za-z0-9_-]{8,}|[A-Za-z0-9_-]{10,})\b/g,
    (match: string) => {
      const body = match.slice(3);
      if (body.length >= 16 || /\d/.test(body) || /^(?:proj|ant|live|test)-/.test(body)) {
        return "[REDACTED]";
      }
      return match;
    },
  );

  // 5. GitHub classic & fine-grained personal access tokens
  text = text.replace(/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{12,}\b/g, "[REDACTED]");
  text = text.replace(/\bgithub_pat_[A-Za-z0-9_]{16,}\b/g, "[REDACTED]");

  // 6. Slack bot/user/app tokens
  text = text.replace(/\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g, "[REDACTED]");

  // 7. Looper device / operator tokens
  text = text.replace(/\blooper_(?:dev|tok|op)_[A-Za-z0-9_-]{8,}\b/g, "[REDACTED]");

  // 8. AWS access key IDs
  text = text.replace(/\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, "[REDACTED]");

  return text;
}

function safeSliceCodeUnits(text: string, maxLen: number): string {
  if (maxLen <= 0) return "";
  if (text.length <= maxLen) return text;
  let end = maxLen;
  const lastCode = text.charCodeAt(end - 1);
  // Avoid cutting in the middle of a UTF-16 surrogate pair
  if (lastCode >= 0xd800 && lastCode <= 0xdbff) {
    end -= 1;
  }
  return text.slice(0, end);
}

export function truncateClipboardText(
  text: string,
  maxChars: number = MAX_CLIPBOARD_TEXT_CHARS,
): { text: string; truncated: boolean; originalChars: number } {
  const limit = Math.max(1, Math.floor(maxChars));
  const originalChars = text.length;
  if (originalChars <= limit) {
    return { text, truncated: false, originalChars };
  }
  if (limit <= TRUNCATION_INDICATOR.length) {
    return {
      text: safeSliceCodeUnits(text, limit),
      truncated: true,
      originalChars,
    };
  }
  const budget = limit - TRUNCATION_INDICATOR.length;
  const head = safeSliceCodeUnits(text, budget).trimEnd();
  return {
    text: `${head}${TRUNCATION_INDICATOR}`,
    truncated: true,
    originalChars,
  };
}

function sanitizeSingleLine(raw: string | null | undefined, maxLen = 240): string | null {
  if (!raw || typeof raw !== "string") return null;
  const cleaned = raw.replace(/[\r\n\t]+/g, " ").replace(/\s+/g, " ").trim();
  if (!cleaned) return null;
  return cleaned.length > maxLen ? `${safeSliceCodeUnits(cleaned, maxLen - 1).trimEnd()}…` : cleaned;
}

/**
 * Best-effort non-blocking macOS frontmost application & window title reader.
 * Enforces a strict timeout (default 800ms) and gracefully returns null fields
 * on non-macOS platforms, permission errors, timeouts, or when Looper itself
 * is frontmost. Never throws.
 */
export async function readMacFrontmostApp(
  options?: ReadMacFrontmostAppOptions,
): Promise<FrontmostAppSnapshot> {
  const platform = options?.platform ?? process.platform;
  if (platform !== "darwin") {
    return { appName: null, windowTitle: null };
  }

  const timeoutMs =
    typeof options?.timeoutMs === "number" && options.timeoutMs > 0
      ? options.timeoutMs
      : DEFAULT_FRONTMOST_TIMEOUT_MS;

  const execFileFn: ExecFileWithOutput =
    options?.execFileFn ??
    ((file, args, execOpts, cb) =>
      nodeExecFile(file, args, { ...execOpts, encoding: "utf8" }, (err, stdout, stderr) => {
        cb(err, typeof stdout === "string" ? stdout : "", typeof stderr === "string" ? stderr : "");
      }));

  return new Promise<FrontmostAppSnapshot>((resolve) => {
    let settled = false;
    let handle: ExecFileHandle | void;

    const finish = (result: FrontmostAppSnapshot) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(result);
    };

    const timer = setTimeout(() => {
      try {
        handle?.kill?.("SIGKILL");
      } catch {
        // Ignore cleanup failure
      }
      finish({ appName: null, windowTitle: null });
    }, timeoutMs);

    try {
      handle = execFileFn(
        "osascript",
        ["-e", MAC_FRONTMOST_APPLESCRIPT],
        { timeout: timeoutMs, maxBuffer: 64 * 1024 },
        (error, stdout) => {
          if (error || typeof stdout !== "string") {
            finish({ appName: null, windowTitle: null });
            return;
          }
          const lines = stdout.replace(/\r\n/g, "\n").split("\n");
          const appName = sanitizeSingleLine(lines[0], 120);
          if (!appName || isSelfAppName(appName)) {
            finish({ appName: null, windowTitle: null });
            return;
          }
          const rawTitle = sanitizeSingleLine(lines[1], 240);
          const windowTitle = rawTitle ? redactSensitiveText(rawTitle) : null;
          finish({ appName, windowTitle });
        },
      );
    } catch {
      finish({ appName: null, windowTitle: null });
    }
  });
}

function formatClipboardImageSummary(img: ClipboardImageSnapshot | null | undefined): string | null {
  if (!img) return null;
  const width = Number(img.width);
  const height = Number(img.height);
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return null;
  }
  const format = (img.format || "PNG").trim().toUpperCase() || "PNG";
  return `${Math.round(width)}×${Math.round(height)} ${format}`;
}

/**
 * Capture an on-demand snapshot of the frontmost non-Looper application and
 * current clipboard text/image metadata. Every reader is isolated so a single
 * failure degrades gracefully to null without throwing.
 */
export async function captureContextSnap(
  options?: CaptureContextSnapOptions,
): Promise<ContextSnapPayload> {
  const maxClipboardChars = options?.maxClipboardChars ?? MAX_CLIPBOARD_TEXT_CHARS;
  const capturedAt = (options?.now ? options.now() : new Date()).toISOString();

  const readFrontmost = async (): Promise<FrontmostAppSnapshot> => {
    try {
      const res = options?.readFrontmostApp
        ? await options.readFrontmostApp()
        : await readMacFrontmostApp({
            platform: options?.platform,
            timeoutMs: options?.frontmostTimeoutMs,
          });
      if (!res) return { appName: null, windowTitle: null };
      const appName = sanitizeSingleLine(res.appName, 120);
      if (!appName || isSelfAppName(appName)) {
        return { appName: null, windowTitle: null };
      }
      const rawTitle = sanitizeSingleLine(res.windowTitle, 240);
      return {
        appName,
        windowTitle: rawTitle ? redactSensitiveText(rawTitle) : null,
      };
    } catch {
      return { appName: null, windowTitle: null };
    }
  };

  const readClipText = async (): Promise<string | null> => {
    if (!options?.readClipboardText) return null;
    try {
      const res = await options.readClipboardText();
      return typeof res === "string" ? res : null;
    } catch {
      return null;
    }
  };

  const readClipImage = async (): Promise<ClipboardImageSnapshot | null> => {
    if (!options?.readClipboardImage) return null;
    try {
      const res = await options.readClipboardImage();
      return res ?? null;
    } catch {
      return null;
    }
  };

  const [frontmost, rawClipboardText, rawClipboardImage] = await Promise.all([
    readFrontmost(),
    readClipText(),
    readClipImage(),
  ]);

  const normalizedClipboard = rawClipboardText
    ? rawClipboardText.replace(/\r\n/g, "\n").trim()
    : "";

  let clipboardText: string | null = null;
  let clipboardTruncated = false;
  let clipboardChars = 0;

  if (normalizedClipboard.length > 0) {
    const redacted = redactSensitiveText(normalizedClipboard);
    const bounded = truncateClipboardText(redacted, maxClipboardChars);
    clipboardText = bounded.text;
    clipboardTruncated = bounded.truncated;
    clipboardChars = bounded.originalChars;
  }

  const clipboardImageSummary = formatClipboardImageSummary(rawClipboardImage);
  const hasClipboardImage = clipboardImageSummary !== null;

  return {
    capturedAt,
    frontmostApp: frontmost.appName,
    windowTitle: frontmost.windowTitle,
    clipboardText,
    clipboardTruncated,
    clipboardChars,
    hasClipboardImage,
    clipboardImageSummary,
  };
}

function chooseMarkdownFence(content: string): string {
  const matches = content.match(/`{3,}/g);
  if (!matches) return "```";
  const longest = matches.reduce((max, run) => Math.max(max, run.length), 3);
  return "`".repeat(longest + 1);
}

/**
 * Format the selected subset of a ContextSnapPayload into a structured Markdown
 * block suitable for attaching to a Quick Ask message. Returns "" when nothing
 * is selected or no selected source has data.
 */
export function formatContextSnapBlock(
  snap: ContextSnapPayload | null | undefined,
  selection: ContextSnapSelection,
  locale: ContextSnapLocale = "en",
): string {
  if (!snap || !selection) return "";

  const isZh = locale === "zh";
  const sections: string[] = [];

  if (selection.includeApp && snap.frontmostApp && !isSelfAppName(snap.frontmostApp)) {
    const appName = sanitizeSingleLine(snap.frontmostApp, 120);
    const title = snap.windowTitle ? redactSensitiveText(sanitizeSingleLine(snap.windowTitle, 240) || "") : "";
    if (appName) {
      const value = title ? `${appName} — ${title}` : appName;
      sections.push(isZh ? `- 前台应用：${value}` : `- Frontmost App: ${value}`);
    }
  }

  if (selection.includeClipboardImage && snap.hasClipboardImage && snap.clipboardImageSummary) {
    sections.push(
      isZh
        ? `- 剪贴板图片：${snap.clipboardImageSummary}`
        : `- Clipboard Image: ${snap.clipboardImageSummary}`,
    );
  }

  if (selection.includeClipboardText && snap.clipboardText && snap.clipboardText.trim()) {
    const safeText = truncateClipboardText(
      redactSensitiveText(snap.clipboardText.replace(/\r\n/g, "\n").trim()),
      MAX_CLIPBOARD_TEXT_CHARS,
    );
    const chars = snap.clipboardChars > 0 ? snap.clipboardChars : safeText.originalChars;
    const isTruncated = snap.clipboardTruncated || safeText.truncated;
    const header = isZh
      ? `- 剪贴板文本（${chars} 字${isTruncated ? "，已截断" : ""}）：`
      : `- Clipboard Text (${chars} chars${isTruncated ? ", truncated" : ""}):`;
    const fence = chooseMarkdownFence(safeText.text);
    sections.push(`${header}\n${fence}text\n${safeText.text}\n${fence}`);
  }

  if (sections.length === 0) {
    return "";
  }

  return `[Context Snapshot]\n${sections.join("\n")}\n[/Context Snapshot]`;
}
