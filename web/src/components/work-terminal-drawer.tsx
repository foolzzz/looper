import { useCallback, useEffect, useRef, useState } from "react";
import { Terminal as XTerm } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { Check, Copy, CornerDownLeft, FolderOpen, Play, Plus, RotateCcw, Send, Square, Terminal, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { sendChat } from "@/lib/api";
import type { DesktopBridgeContext, DesktopWorktreeApp } from "@/lib/desktop-bridge";
import { useWorkLocale } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import { SessionEndedError } from "@/lib/session";
import { cn } from "@/lib/utils";

export interface DesktopTerminalBridge {
  open: (cwd: string) => Promise<{ ok: boolean; sessionId?: string; cwd?: string; error?: string }>;
  write: (sessionId: string, data: string) => Promise<boolean>;
  resize?: (sessionId: string, cols: number, rows: number) => Promise<boolean>;
  close: (sessionId: string) => Promise<boolean>;
  onData: (cb: (event: { sessionId: string; data: string }) => void) => () => void;
  onExit: (cb: (event: { sessionId: string; code: number | null }) => void) => () => void;
}

export function getDesktopTerminalBridge(): DesktopTerminalBridge | null {
  const desktop = (window as unknown as { looperDesktop?: { terminal?: DesktopTerminalBridge } }).looperDesktop;
  return desktop?.terminal ?? null;
}

interface DesktopAppLauncherBridge {
  getContext?: () => Promise<DesktopBridgeContext>;
  listApps: () => Promise<DesktopWorktreeApp[]>;
  openPath: (dirPath: string, appId?: string) => Promise<{ ok: boolean; error?: string }>;
}

function getDesktopAppLauncherBridge(): DesktopAppLauncherBridge | null {
  if (typeof window === "undefined") return null;
  const desktop = (
    window as unknown as {
      looperDesktop?: {
        getContext?: () => Promise<DesktopBridgeContext>;
        listApps?: () => Promise<DesktopWorktreeApp[]>;
        openPath?: (dirPath: string, appId?: string) => Promise<{ ok: boolean; error?: string }>;
      };
    }
  ).looperDesktop;
  if (!desktop || typeof desktop.listApps !== "function" || typeof desktop.openPath !== "function") {
    return null;
  }
  return {
    getContext: typeof desktop.getContext === "function" ? () => desktop.getContext!() : undefined,
    listApps: () => desktop.listApps!(),
    openPath: (dirPath, appId) => desktop.openPath!(dirPath, appId),
  };
}

/** Strip common ANSI escape sequences for plain-text copy and non-canvas fallback rendering. */
export function stripAnsi(raw: string): string {
  // eslint-disable-next-line no-control-regex
  return raw.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "");
}

const MAX_OUTPUT_CHARS = 80_000;
const MAX_TABS = 6;
const SAFE_CLI_SESSION_ID = /^[A-Za-z0-9._:@/-]{1,128}$/;
const DEFAULT_ERROR_SNIPPET_MAX_CHARS = 4000;
const FALLBACK_TRAILING_LINES = 40;
const ERROR_BLOCK_LOOKBACK_LINES = 60;

const ERROR_BLOCK_START_PATTERNS: readonly RegExp[] = [
  /Traceback \(most recent call last\):/,
  /\bFAIL /,
  /\bFAILED /,
  /\bpanic:/,
  /\berror\[E/,
  /npm ERR!/,
];

const ERROR_INLINE_PATTERNS: readonly RegExp[] = [
  /AssertionError/,
  /Error:/,
  /SyntaxError/,
  /TypeError/,
];

const EXIT_CODE_PATTERN = /exit code/i;

function matchesAnyPattern(line: string, patterns: readonly RegExp[]): boolean {
  return patterns.some((pattern) => pattern.test(line));
}

function isSubstantiveErrorLine(line: string): boolean {
  return matchesAnyPattern(line, ERROR_BLOCK_START_PATTERNS) || matchesAnyPattern(line, ERROR_INLINE_PATTERNS);
}

function capSnippetTail(text: string, maxChars: number): string {
  if (text.length <= maxChars) return text;
  const prefix = "...\n";
  if (maxChars <= prefix.length) return text.slice(-maxChars);
  return prefix + text.slice(-(maxChars - prefix.length));
}

function capErrorBlock(text: string, maxChars: number): string {
  if (text.length <= maxChars) return text;
  const sep = "\n...\n";
  if (maxChars < 40) return capSnippetTail(text, maxChars);
  const budget = maxChars - sep.length;
  const headLen = Math.floor(budget * 0.4);
  const tailLen = budget - headLen;
  return text.slice(0, headLen) + sep + text.slice(-tailLen);
}

/**
 * Extract the most recent high-signal error block (or trailing non-empty lines)
 * from raw terminal output, stripped of ANSI sequences and capped to `maxChars`.
 */
export function extractTerminalErrorSnippet(
  rawOutput: string,
  maxChars = DEFAULT_ERROR_SNIPPET_MAX_CHARS,
): string | null {
  if (maxChars <= 0) return null;
  const cleaned = stripAnsi(rawOutput).replace(/\r\n?/g, "\n");
  const nonEmptyLines = cleaned
    .split("\n")
    .map((line) => line.trimEnd())
    .filter((line) => line.trim().length > 0);
  if (nonEmptyLines.length === 0) return null;

  let lastMatchIdx = -1;
  for (let i = nonEmptyLines.length - 1; i >= 0; i -= 1) {
    const line = nonEmptyLines[i];
    if (isSubstantiveErrorLine(line) || EXIT_CODE_PATTERN.test(line)) {
      lastMatchIdx = i;
      break;
    }
  }

  if (lastMatchIdx === -1) {
    const trailing = nonEmptyLines.slice(-FALLBACK_TRAILING_LINES).join("\n");
    return capSnippetTail(trailing, maxChars);
  }

  // If the bottom-most match is only an exit-code footer, look upward for the
  // substantive error message that preceded it so we keep the actual failure.
  let anchorIdx = lastMatchIdx;
  if (!isSubstantiveErrorLine(nonEmptyLines[anchorIdx]) && EXIT_CODE_PATTERN.test(nonEmptyLines[anchorIdx])) {
    const floor = Math.max(0, anchorIdx - ERROR_BLOCK_LOOKBACK_LINES);
    for (let i = anchorIdx - 1; i >= floor; i -= 1) {
      if (isSubstantiveErrorLine(nonEmptyLines[i])) {
        anchorIdx = i;
        break;
      }
    }
  }

  let startIdx = anchorIdx;
  if (/npm ERR!/.test(nonEmptyLines[anchorIdx])) {
    while (startIdx > 0 && /npm ERR!/.test(nonEmptyLines[startIdx - 1])) {
      startIdx -= 1;
    }
  } else if (/\bFAILED /.test(nonEmptyLines[anchorIdx])) {
    while (startIdx > 0 && /\bFAILED /.test(nonEmptyLines[startIdx - 1])) {
      startIdx -= 1;
    }
  } else if (matchesAnyPattern(nonEmptyLines[anchorIdx], ERROR_INLINE_PATTERNS)) {
    const floor = Math.max(0, anchorIdx - ERROR_BLOCK_LOOKBACK_LINES);
    for (let i = anchorIdx - 1; i >= floor; i -= 1) {
      const line = nonEmptyLines[i];
      if (matchesAnyPattern(line, ERROR_BLOCK_START_PATTERNS)) {
        startIdx = i;
        if (/npm ERR!/.test(line)) {
          while (startIdx > 0 && /npm ERR!/.test(nonEmptyLines[startIdx - 1])) {
            startIdx -= 1;
          }
        }
        break;
      }
    }
  }

  const block = nonEmptyLines.slice(startIdx).join("\n");
  return capErrorBlock(block, maxChars);
}

function formatTerminalErrorPrompt(snippet: string, cwd: string, isZh: boolean): string {
  const trimmedCwd = cwd.trim();
  if (isZh) {
    const scope = trimmedCwd ? `（工作目录：\`${trimmedCwd}\`）` : "";
    return `请分析以下终端报错并定位修复${scope}：\n\n\`\`\`text\n${snippet}\n\`\`\``;
  }
  const scope = trimmedCwd ? ` (working directory: \`${trimmedCwd}\`)` : "";
  return `Please diagnose and fix the following terminal error${scope}:\n\n\`\`\`text\n${snippet}\n\`\`\``;
}

/** Derive a safe native CLI resume command from a run's runtime type and session ID. */
export function buildCliResumeCommand(
  runtimeType: string | null | undefined,
  sessionId?: string | null,
): string | null {
  const runtime = (runtimeType || "").trim().toLowerCase();
  const sid = (sessionId || "").trim();
  const validSid = sid && SAFE_CLI_SESSION_ID.test(sid) ? sid : null;
  if (runtime === "claude-code" || runtime === "claude") {
    return validSid ? `claude --resume ${validSid}` : "claude";
  }
  if (runtime === "codex") {
    return validSid ? `codex resume ${validSid}` : "codex";
  }
  if (runtime === "agy") {
    return "agy";
  }
  if (runtime === "grok") {
    return validSid ? `grok --continue ${validSid}` : "grok";
  }
  return null;
}

function canMountXterm(): boolean {
  if (typeof window === "undefined" || typeof document === "undefined") return false;
  try {
    const canvas = document.createElement("canvas");
    return typeof canvas.getContext === "function" && canvas.getContext("2d") !== null;
  } catch {
    return false;
  }
}

interface TerminalTabSpec {
  id: string;
  title: string;
  kind: "shell" | "resume";
  initialCommand: string | null;
}

interface TerminalTabState {
  sessionId: string | null;
  exited: boolean;
  error: string;
  hasOutput: boolean;
  hasSelection: boolean;
}

interface TerminalPaneHandle {
  clear: () => void;
  getCopyText: () => string;
  getSelectionText: () => string;
  getBufferText: () => string;
  sendInterrupt: () => void;
  sendCommand: (cmd: string) => void;
  restart: () => void;
}

function TerminalTabPane({
  tab,
  cwd,
  bridge,
  active,
  onStateChange,
  registerHandle,
}: {
  tab: TerminalTabSpec;
  cwd: string;
  bridge: DesktopTerminalBridge;
  active: boolean;
  onStateChange: (tabId: string, state: TerminalTabState) => void;
  registerHandle: (tabId: string, handle: TerminalPaneHandle | null) => void;
}) {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [output, setOutput] = useState("");
  const [error, setError] = useState("");
  const [exited, setExited] = useState(false);
  const [command, setCommand] = useState("");
  const [restartToken, setRestartToken] = useState(0);
  const [useXterm, setUseXterm] = useState(() => canMountXterm());
  const [hasOutput, setHasOutput] = useState(false);
  const [hasSelection, setHasSelection] = useState(false);

  const containerRef = useRef<HTMLDivElement>(null);
  const outputRef = useRef<HTMLPreElement>(null);
  const xtermRef = useRef<XTerm | null>(null);
  const fitAddonRef = useRef<FitAddon | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const exitedRef = useRef(false);
  const hasOutputRef = useRef(false);
  const plainBufferRef = useRef("");
  const pendingCmdRef = useRef<string | null>(tab.initialCommand);
  const lastSizeRef = useRef<{ cols: number; rows: number } | null>(null);

  sessionIdRef.current = sessionId;
  exitedRef.current = exited;
  hasOutputRef.current = hasOutput;

  const readSelectionText = useCallback((): string => {
    const xtermSel = xtermRef.current?.getSelection();
    if (xtermSel && xtermSel.trim().length > 0) return xtermSel;
    if (typeof window === "undefined" || typeof window.getSelection !== "function") return "";
    const domSel = window.getSelection();
    if (!domSel) return "";
    const text = domSel.toString();
    if (!text.trim()) return "";
    const anchor = domSel.anchorNode;
    if (anchor && containerRef.current && !containerRef.current.contains(anchor)) {
      return "";
    }
    return text;
  }, []);

  useEffect(() => {
    onStateChange(tab.id, { sessionId, exited, error, hasOutput, hasSelection });
  }, [tab.id, sessionId, exited, error, hasOutput, hasSelection, onStateChange]);

  const sendResize = useCallback((sid: string | null, cols: number, rows: number) => {
    if (!sid || !bridge.resize) return;
    const prev = lastSizeRef.current;
    if (prev && prev.cols === cols && prev.rows === rows) return;
    lastSizeRef.current = { cols, rows };
    void bridge.resize(sid, cols, rows);
  }, [bridge]);

  const fitAndResize = useCallback(() => {
    const sid = sessionIdRef.current;
    if (xtermRef.current && fitAddonRef.current) {
      try {
        fitAddonRef.current.fit();
        sendResize(sid, xtermRef.current.cols, xtermRef.current.rows);
      } catch {
        // Ignore fit errors while container is hidden or zero-sized.
      }
      return;
    }
    const el = containerRef.current;
    if (!el || !sid || !bridge.resize) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const cols = Math.max(20, Math.min(500, Math.floor(rect.width / 8)));
    const rows = Math.max(5, Math.min(200, Math.floor(rect.height / 18)));
    sendResize(sid, cols, rows);
  }, [bridge, sendResize]);

  // Mount xterm.js when running in a real canvas-capable browser / Electron environment.
  useEffect(() => {
    if (!useXterm) return;
    const hostEl = containerRef.current;
    if (!hostEl) return;

    let term: XTerm | null = null;
    let fit: FitAddon | null = null;
    try {
      term = new XTerm({
        cursorBlink: true,
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
        fontSize: 12,
        lineHeight: 1.35,
        scrollback: 5000,
        theme: {
          background: "#0f1117",
          foreground: "#e4e7ef",
          cursor: "#7aa2f7",
          selectionBackground: "rgba(122, 162, 247, 0.3)",
        },
      });
      fit = new FitAddon();
      term.loadAddon(fit);
      term.open(hostEl);
      fit.fit();
    } catch {
      term?.dispose();
      setUseXterm(false);
      return;
    }

    xtermRef.current = term;
    fitAddonRef.current = fit;

    const dataDisposable = term.onData((data) => {
      const sid = sessionIdRef.current;
      if (sid && !exitedRef.current) {
        void bridge.write(sid, data);
      }
    });
    const resizeDisposable = term.onResize(({ cols, rows }) => {
      if (!exitedRef.current) {
        sendResize(sessionIdRef.current, cols, rows);
      }
    });
    const selectionDisposable = term.onSelectionChange(() => {
      setHasSelection(Boolean(term?.getSelection().trim()));
    });

    if (plainBufferRef.current) {
      term.write(plainBufferRef.current);
    }

    return () => {
      dataDisposable.dispose();
      resizeDisposable.dispose();
      selectionDisposable.dispose();
      term?.dispose();
      xtermRef.current = null;
      fitAddonRef.current = null;
    };
  }, [useXterm, bridge, sendResize]);

  // Track DOM selection changes while this tab is active (fallback <pre> or mocked selection).
  useEffect(() => {
    if (!active || typeof document === "undefined") return;
    const onSelectionChange = () => {
      setHasSelection(Boolean(readSelectionText().trim()));
    };
    document.addEventListener("selectionchange", onSelectionChange);
    return () => document.removeEventListener("selectionchange", onSelectionChange);
  }, [active, readSelectionText]);

  // Observe container resize to fit xterm and notify desktop PTY.
  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (active) fitAndResize();
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [active, fitAndResize]);

  // Fit and focus when tab becomes active or session connects.
  useEffect(() => {
    if (!active) return;
    fitAndResize();
    if (xtermRef.current) {
      try {
        xtermRef.current.focus();
      } catch {
        // Ignore focus failure.
      }
    }
  }, [active, sessionId, fitAndResize]);

  // Open and manage the underlying PTY session for this tab.
  useEffect(() => {
    if (!cwd) return;
    let alive = true;
    let openedId: string | null = null;
    setError("");
    setExited(false);
    setOutput("");
    setHasOutput(false);
    setHasSelection(false);
    hasOutputRef.current = false;
    plainBufferRef.current = "";
    lastSizeRef.current = null;
    xtermRef.current?.reset();

    const unsubData = bridge.onData((ev) => {
      if (!alive || ev.sessionId !== openedId) return;
      if (xtermRef.current) {
        xtermRef.current.write(ev.data);
      }
      const cleaned = stripAnsi(ev.data);
      const next = plainBufferRef.current + cleaned;
      plainBufferRef.current = next.length > MAX_OUTPUT_CHARS ? next.slice(-MAX_OUTPUT_CHARS) : next;
      if (!hasOutputRef.current && plainBufferRef.current.trim().length > 0) {
        hasOutputRef.current = true;
        setHasOutput(true);
      }
      if (!xtermRef.current) {
        setOutput(plainBufferRef.current);
      }
    });

    const unsubExit = bridge.onExit((ev) => {
      if (!alive || ev.sessionId !== openedId) return;
      setExited(true);
      if (xtermRef.current) {
        xtermRef.current.write(`\r\n[process exited${ev.code !== null ? ` (${ev.code})` : ""}]\r\n`);
      }
    });

    bridge.open(cwd).then((res) => {
      if (!alive) {
        if (res.ok && res.sessionId) void bridge.close(res.sessionId);
        return;
      }
      if (!res.ok || !res.sessionId) {
        setError(res.error || "无法启动本地终端");
        return;
      }
      openedId = res.sessionId;
      sessionIdRef.current = res.sessionId;
      setSessionId(res.sessionId);
      if (xtermRef.current) {
        sendResize(res.sessionId, xtermRef.current.cols, xtermRef.current.rows);
      }
      if (pendingCmdRef.current) {
        const cmd = pendingCmdRef.current;
        pendingCmdRef.current = null;
        void bridge.write(res.sessionId, `${cmd}\r`);
      }
    }).catch((err: unknown) => {
      if (alive) setError(err instanceof Error ? err.message : String(err));
    });

    return () => {
      alive = false;
      unsubData();
      unsubExit();
      if (openedId) void bridge.close(openedId);
      sessionIdRef.current = null;
      setSessionId(null);
    };
  }, [bridge, cwd, restartToken, sendResize]);

  // Register imperative handle for toolbar controls.
  useEffect(() => {
    registerHandle(tab.id, {
      clear: () => {
        xtermRef.current?.clear();
        plainBufferRef.current = "";
        hasOutputRef.current = false;
        setHasOutput(false);
        setHasSelection(false);
        setOutput("");
      },
      getCopyText: () => {
        const sel = readSelectionText();
        if (sel) return sel;
        return plainBufferRef.current;
      },
      getSelectionText: () => readSelectionText(),
      getBufferText: () => plainBufferRef.current,
      sendInterrupt: () => {
        if (sessionIdRef.current && !exitedRef.current) {
          void bridge.write(sessionIdRef.current, "\x03");
        }
      },
      sendCommand: (cmd: string) => {
        if (sessionIdRef.current && !exitedRef.current) {
          void bridge.write(sessionIdRef.current, `${cmd}\r`);
        } else {
          pendingCmdRef.current = cmd;
          setRestartToken((n) => n + 1);
        }
      },
      restart: () => {
        setRestartToken((n) => n + 1);
      },
    });
    return () => registerHandle(tab.id, null);
  }, [tab.id, bridge, readSelectionText, registerHandle]);

  useEffect(() => {
    const el = outputRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [output]);

  const sendLine = (e: React.FormEvent) => {
    e.preventDefault();
    if (!sessionId || exited) return;
    void bridge.write(sessionId, `${command}\n`);
    setCommand("");
  };

  return (
    <div
      role="tabpanel"
      aria-label={tab.title}
      data-terminal-tab-pane={tab.id}
      className={cn("min-h-0 flex-1 flex-col", active ? "flex" : "hidden")}
    >
      {error ? (
        <p role="alert" className="p-3 text-xs text-destructive">{error}</p>
      ) : useXterm ? (
        <div
          ref={containerRef}
          data-xterm-host=""
          className="min-h-0 flex-1 overflow-hidden bg-[#0f1117] px-2 py-1"
        />
      ) : (
        <>
          <div ref={containerRef} className="flex min-h-0 flex-1 flex-col overflow-hidden">
            <pre
              ref={outputRef}
              className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-all bg-background/80 px-3 py-2 font-mono text-xs leading-5 text-foreground/90"
            >
              {output || "正在连接终端…"}
            </pre>
          </div>
          <form onSubmit={sendLine} className="flex items-center gap-1.5 border-t border-border/80 bg-card px-2.5 py-1.5">
            <span className="font-mono text-xs text-primary">$</span>
            <input
              type="text"
              value={command}
              disabled={!sessionId || exited}
              onChange={(e) => setCommand(e.target.value)}
              placeholder={exited ? "终端已退出，点击上方「重启」重新打开" : "输入命令后按 Enter 执行…"}
              aria-label="终端命令输入"
              className="min-w-0 flex-1 bg-transparent font-mono text-xs text-foreground placeholder:text-muted-foreground outline-none"
            />
            <Button type="submit" variant="ghost" size="sm" disabled={!sessionId || exited} className="h-6 px-2 text-xs">
              <CornerDownLeft className="h-3 w-3" aria-hidden="true" />
            </Button>
          </form>
        </>
      )}
    </div>
  );
}

export function WorkTerminalDrawer({
  cwd,
  open,
  onClose,
  resumeCommand,
  taskId,
  onSendToAgent,
}: {
  cwd: string;
  open: boolean;
  onClose: () => void;
  resumeCommand?: string | null;
  taskId?: string | null;
  onSendToAgent?: (prompt: string) => void | Promise<void>;
}) {
  const { isZh, tx } = useWorkLocale();
  const bridge = getDesktopTerminalBridge();
  const nextSeqRef = useRef(1);
  const [tabs, setTabs] = useState<TerminalTabSpec[]>([]);
  const [activeTabId, setActiveTabId] = useState<string>("");
  const [tabStates, setTabStates] = useState<Record<string, TerminalTabState>>({});
  const [copied, setCopied] = useState(false);
  const [pathCopied, setPathCopied] = useState(false);
  const [sendingToAgent, setSendingToAgent] = useState(false);
  const [desktopApps, setDesktopApps] = useState<DesktopWorktreeApp[]>([]);
  const [selectedAppId, setSelectedAppId] = useState<string>("");
  const [feedback, setFeedback] = useState<{ kind: "notice" | "error"; text: string } | null>(null);
  const handlesRef = useRef<Map<string, TerminalPaneHandle>>(new Map());
  const copyTimerRef = useRef<number | null>(null);
  const pathCopyTimerRef = useRef<number | null>(null);
  const feedbackTimerRef = useRef<number | null>(null);

  const trimmedCwd = cwd.trim();
  const trimmedTaskId = (taskId || "").trim();

  const clearFeedback = useCallback(() => {
    if (feedbackTimerRef.current !== null) {
      window.clearTimeout(feedbackTimerRef.current);
      feedbackTimerRef.current = null;
    }
    setFeedback(null);
  }, []);

  const showNotice = useCallback((text: string) => {
    if (feedbackTimerRef.current !== null) window.clearTimeout(feedbackTimerRef.current);
    setFeedback({ kind: "notice", text });
    feedbackTimerRef.current = window.setTimeout(() => {
      setFeedback(null);
      feedbackTimerRef.current = null;
    }, 3000);
  }, []);

  const showError = useCallback((text: string) => {
    if (feedbackTimerRef.current !== null) {
      window.clearTimeout(feedbackTimerRef.current);
      feedbackTimerRef.current = null;
    }
    setFeedback({ kind: "error", text });
  }, []);

  useEffect(() => {
    if (!open || !bridge || !cwd) {
      setTabs([]);
      setActiveTabId("");
      setTabStates({});
      clearFeedback();
      nextSeqRef.current = 1;
      return;
    }
    const firstId = "tab-1";
    nextSeqRef.current = 2;
    setTabs([{ id: firstId, title: "Shell 1", kind: "shell", initialCommand: null }]);
    setActiveTabId(firstId);
    setTabStates({});
  }, [open, bridge, cwd, clearFeedback]);

  useEffect(() => {
    if (!open || !trimmedCwd) {
      setDesktopApps([]);
      return;
    }
    const launcher = getDesktopAppLauncherBridge();
    if (!launcher) {
      setDesktopApps([]);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        if (launcher.getContext) {
          const ctx = await launcher.getContext();
          if (cancelled) return;
          if (ctx && ctx.isLocalServer === false) {
            setDesktopApps([]);
            return;
          }
        }
        const apps = await launcher.listApps();
        if (cancelled) return;
        const valid = Array.isArray(apps)
          ? apps.filter((a): a is DesktopWorktreeApp => Boolean(a && typeof a.id === "string" && typeof a.label === "string"))
          : [];
        setDesktopApps(valid);
      } catch {
        if (!cancelled) setDesktopApps([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, trimmedCwd]);

  useEffect(() => () => {
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    if (pathCopyTimerRef.current !== null) window.clearTimeout(pathCopyTimerRef.current);
    if (feedbackTimerRef.current !== null) window.clearTimeout(feedbackTimerRef.current);
  }, []);

  const handleStateChange = useCallback((tabId: string, state: TerminalTabState) => {
    setTabStates((prev) => {
      const cur = prev[tabId];
      if (
        cur
        && cur.sessionId === state.sessionId
        && cur.exited === state.exited
        && cur.error === state.error
        && cur.hasOutput === state.hasOutput
        && cur.hasSelection === state.hasSelection
      ) {
        return prev;
      }
      return { ...prev, [tabId]: state };
    });
  }, []);

  const registerHandle = useCallback((tabId: string, handle: TerminalPaneHandle | null) => {
    if (handle) {
      handlesRef.current.set(tabId, handle);
    } else {
      handlesRef.current.delete(tabId);
    }
  }, []);

  if (!open || !bridge) return null;

  const trimmedResume = (resumeCommand || "").trim();
  const activeState = tabStates[activeTabId];

  const handleAddTab = () => {
    if (tabs.length >= MAX_TABS) return;
    const seq = nextSeqRef.current;
    nextSeqRef.current += 1;
    const newTab: TerminalTabSpec = {
      id: `tab-${seq}`,
      title: `Shell ${seq}`,
      kind: "shell",
      initialCommand: null,
    };
    setTabs((prev) => [...prev, newTab]);
    setActiveTabId(newTab.id);
  };

  const handleCloseTab = (tabId: string) => {
    const idx = tabs.findIndex((t) => t.id === tabId);
    if (idx === -1) return;
    const remaining = tabs.filter((t) => t.id !== tabId);
    setTabs(remaining);
    setTabStates((prev) => {
      const copy = { ...prev };
      delete copy[tabId];
      return copy;
    });
    if (remaining.length === 0) {
      onClose();
      return;
    }
    if (activeTabId === tabId) {
      const fallback = remaining[Math.max(0, idx - 1)] ?? remaining[0];
      setActiveTabId(fallback.id);
    }
  };

  const handleResumeNativeCli = () => {
    if (!trimmedResume) return;
    if (tabs.length >= MAX_TABS) {
      handlesRef.current.get(activeTabId)?.sendCommand(trimmedResume);
      return;
    }
    const seq = nextSeqRef.current;
    nextSeqRef.current += 1;
    const resumeTab: TerminalTabSpec = {
      id: `tab-${seq}`,
      title: "Agent CLI",
      kind: "resume",
      initialCommand: trimmedResume,
    };
    setTabs((prev) => [...prev, resumeTab]);
    setActiveTabId(resumeTab.id);
  };

  const handleCopy = async () => {
    const text = handlesRef.current.get(activeTabId)?.getCopyText() ?? "";
    if (!text) return;
    try {
      await navigator.clipboard?.writeText(text);
      setCopied(true);
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard API may be unavailable in restricted contexts.
    }
  };

  const handleCopyPath = async () => {
    if (!trimmedCwd) return;
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error(tx("当前环境不支持剪贴板写入", "Clipboard API is unavailable"));
      }
      await navigator.clipboard.writeText(trimmedCwd);
      setPathCopied(true);
      if (pathCopyTimerRef.current !== null) window.clearTimeout(pathCopyTimerRef.current);
      pathCopyTimerRef.current = window.setTimeout(() => setPathCopied(false), 1500);
    } catch (err) {
      showError(err instanceof Error && err.message ? err.message : tx("复制目录失败", "Could not copy path"));
    }
  };

  const activeDesktopApp = desktopApps.length > 0
    ? (desktopApps.find((app) => app.id === selectedAppId) ?? desktopApps[0])
    : null;

  const handleOpenInApp = async () => {
    if (!trimmedCwd || !activeDesktopApp) return;
    const launcher = getDesktopAppLauncherBridge();
    if (!launcher) return;
    clearFeedback();
    try {
      const res = await launcher.openPath(trimmedCwd, activeDesktopApp.id);
      if (!res?.ok) {
        showError(res?.error || tx(`无法在 ${activeDesktopApp.label} 中打开目录`, `Could not open path in ${activeDesktopApp.label}`));
      }
    } catch (err) {
      showError(
        err instanceof Error && err.message
          ? err.message
          : tx(`无法在 ${activeDesktopApp.label} 中打开目录`, `Could not open path in ${activeDesktopApp.label}`),
      );
    }
  };

  const canSendError = Boolean(activeState?.hasSelection || activeState?.hasOutput);

  const handleSendErrorToAgent = async () => {
    if (sendingToAgent) return;
    const handle = handlesRef.current.get(activeTabId);
    if (!handle) return;
    const selected = stripAnsi(handle.getSelectionText()).trim();
    const snippet = selected
      ? capErrorBlock(selected, DEFAULT_ERROR_SNIPPET_MAX_CHARS)
      : extractTerminalErrorSnippet(handle.getBufferText());
    if (!snippet) return;

    const prompt = formatTerminalErrorPrompt(snippet, trimmedCwd, isZh);
    setSendingToAgent(true);
    clearFeedback();
    try {
      if (onSendToAgent) {
        await onSendToAgent(prompt);
        showNotice(tx("已发送报错给智能体", "Sent error to agent"));
      } else if (trimmedTaskId) {
        const sessionId = `task-chat:${trimmedTaskId}`;
        const target = { kind: "task" as const, task_id: trimmedTaskId };
        try {
          await sendChat(prompt, sessionId, randomId(), target, { delivery: "steer" });
        } catch (err) {
          if (err instanceof SessionEndedError) throw err;
          await sendChat(prompt, sessionId, randomId(), target);
        }
        showNotice(tx("已发送报错给智能体", "Sent error to agent"));
      } else {
        if (!navigator.clipboard?.writeText) {
          throw new Error(tx("当前环境不支持剪贴板写入", "Clipboard API is unavailable"));
        }
        await navigator.clipboard.writeText(prompt);
        showNotice(tx("已复制报错提示词到剪贴板", "Error prompt copied to clipboard"));
      }
    } catch (err) {
      showError(err instanceof Error && err.message ? err.message : tx("发送报错失败", "Failed to send error to agent"));
    } finally {
      setSendingToAgent(false);
    }
  };

  return (
    <section
      aria-label={tx("工作区终端", "Workspace terminal")}
      className="flex h-64 shrink-0 flex-col border-t border-border bg-card/95"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/80 bg-muted/30 px-2.5 py-1 text-xs">
        <div className="flex min-w-0 items-center gap-1.5 overflow-x-auto">
          <Terminal className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <div role="tablist" aria-label={tx("终端标签", "Terminal tabs")} className="flex items-center gap-1">
            {tabs.map((tab) => {
              const isSelected = tab.id === activeTabId;
              const st = tabStates[tab.id];
              return (
                <div
                  key={tab.id}
                  className={cn(
                    "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] transition-colors",
                    isSelected
                      ? "border-primary/40 bg-background font-medium text-foreground shadow-xs"
                      : "border-transparent text-muted-foreground hover:bg-accent/60 hover:text-foreground",
                  )}
                >
                  <button
                    type="button"
                    role="tab"
                    aria-selected={isSelected}
                    onClick={() => setActiveTabId(tab.id)}
                    className="inline-flex items-center gap-1 focus-visible:outline-none"
                  >
                    <span>{tab.title}</span>
                    {st?.exited && (
                      <span className="rounded bg-muted px-1 text-[9px] text-muted-foreground">{tx("已退出", "Exited")}</span>
                    )}
                  </button>
                  <button
                    type="button"
                    aria-label={tx(`关闭标签 ${tab.title}`, `Close tab ${tab.title}`)}
                    title={tx(`关闭 ${tab.title}`, `Close ${tab.title}`)}
                    onClick={() => handleCloseTab(tab.id)}
                    className="ml-0.5 rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground"
                  >
                    <X className="h-2.5 w-2.5" aria-hidden="true" />
                  </button>
                </div>
              );
            })}
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={tx("新建终端标签", "New terminal tab")}
              title={tx("新建终端标签", "New terminal tab")}
              disabled={tabs.length >= MAX_TABS}
              onClick={handleAddTab}
              className="h-6 w-6 shrink-0"
            >
              <Plus className="h-3 w-3" aria-hidden="true" />
            </Button>
          </div>
          {trimmedCwd && (
            <div className="flex min-w-0 items-center gap-1">
              <span className="hidden max-w-44 truncate font-mono text-[11px] text-muted-foreground lg:inline" title={trimmedCwd}>
                {trimmedCwd}
              </span>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                aria-label={tx("复制目录", "Copy Path")}
                title={tx(`复制目录：${trimmedCwd}`, `Copy path: ${trimmedCwd}`)}
                className="h-6 shrink-0 gap-1 px-1.5 text-[11px]"
                onClick={() => void handleCopyPath()}
              >
                {pathCopied ? (
                  <Check className="h-3 w-3 text-emerald-500" aria-hidden="true" />
                ) : (
                  <Copy className="h-3 w-3" aria-hidden="true" />
                )}
                {pathCopied ? tx("已复制目录", "Path copied") : tx("复制目录", "Copy Path")}
              </Button>
              {activeDesktopApp && (
                <span className="inline-flex shrink-0 items-center gap-1">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    aria-label={tx(`在 ${activeDesktopApp.label} 中打开`, `Open in ${activeDesktopApp.label}`)}
                    title={tx(`在 ${activeDesktopApp.label} 中打开：${trimmedCwd}`, `Open in ${activeDesktopApp.label}: ${trimmedCwd}`)}
                    className="h-6 gap-1 px-1.5 text-[11px]"
                    onClick={() => void handleOpenInApp()}
                  >
                    <FolderOpen className="h-3 w-3" aria-hidden="true" />
                    {activeDesktopApp.label}
                  </Button>
                  {desktopApps.length > 1 && (
                    <select
                      aria-label={tx("选择打开目录的应用", "Choose application to open worktree")}
                      value={activeDesktopApp.id}
                      onChange={(e) => setSelectedAppId(e.target.value)}
                      className="h-6 rounded-md border border-border bg-background px-1 text-[11px] text-foreground"
                    >
                      {desktopApps.map((app) => (
                        <option key={app.id} value={app.id}>{app.label}</option>
                      ))}
                    </select>
                  )}
                </span>
              )}
            </div>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {trimmedResume && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-6 gap-1 px-2 text-[11px]"
              title={tx(`在新标签中执行原生 CLI 接管：${trimmedResume}`, `Open native CLI handoff tab: ${trimmedResume}`)}
              onClick={handleResumeNativeCli}
            >
              <Play className="h-3 w-3" aria-hidden="true" />
              {tx("接管原生 CLI", "Resume CLI")}
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-label={tx("报错发给智能体", "Send Error to Agent")}
            title={tx("提取当前选中内容或最近报错发送给智能体", "Send selected text or recent terminal error to agent")}
            disabled={!canSendError || sendingToAgent}
            className="h-6 gap-1 px-2 text-[11px]"
            onClick={() => void handleSendErrorToAgent()}
          >
            <Send className="h-3 w-3" aria-hidden="true" />
            {sendingToAgent ? tx("发送中…", "Sending…") : tx("报错发给智能体", "Send Error to Agent")}
          </Button>
          {activeState?.sessionId && !activeState.exited && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px]"
              title={tx("发送 Ctrl+C", "Send Ctrl+C")}
              onClick={() => handlesRef.current.get(activeTabId)?.sendInterrupt()}
            >
              <Square className="mr-1 h-3 w-3" aria-hidden="true" />
              Ctrl+C
            </Button>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={tx("复制终端输出", "Copy terminal output")}
            className="h-6 px-1.5 text-[11px]"
            onClick={() => void handleCopy()}
          >
            {copied ? <Check className="mr-1 h-3 w-3 text-emerald-500" aria-hidden="true" /> : <Copy className="mr-1 h-3 w-3" aria-hidden="true" />}
            {copied ? tx("已复制", "Copied") : tx("复制", "Copy")}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={tx("清空终端", "Clear terminal")}
            className="h-6 px-1.5 text-[11px]"
            onClick={() => handlesRef.current.get(activeTabId)?.clear()}
          >
            <Trash2 className="mr-1 h-3 w-3" aria-hidden="true" />
            {tx("清屏", "Clear")}
          </Button>
          {(activeState?.exited || activeState?.error) && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px]"
              onClick={() => handlesRef.current.get(activeTabId)?.restart()}
            >
              <RotateCcw className="mr-1 h-3 w-3" aria-hidden="true" />
              {tx("重启", "Restart")}
            </Button>
          )}
          <Button type="button" variant="ghost" size="icon" aria-label={tx("关闭终端", "Close terminal")} className="h-6 w-6" onClick={onClose}>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      </div>

      {feedback && (
        <div
          role={feedback.kind === "error" ? "alert" : "status"}
          className={cn(
            "flex items-center justify-between gap-2 border-b border-border/60 px-3 py-1 text-[11px]",
            feedback.kind === "error"
              ? "bg-destructive/10 text-destructive"
              : "bg-primary/10 text-foreground",
          )}
        >
          <span className="truncate">{feedback.text}</span>
          <button
            type="button"
            aria-label={tx("关闭提示", "Dismiss notice")}
            onClick={clearFeedback}
            className="rounded p-0.5 opacity-70 hover:opacity-100"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}

      {tabs.map((tab) => (
        <TerminalTabPane
          key={tab.id}
          tab={tab}
          cwd={cwd}
          bridge={bridge}
          active={tab.id === activeTabId}
          onStateChange={handleStateChange}
          registerHandle={registerHandle}
        />
      ))}
    </section>
  );
}
