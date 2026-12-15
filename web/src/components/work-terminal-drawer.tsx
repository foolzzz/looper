import { useCallback, useEffect, useRef, useState } from "react";
import { Terminal as XTerm } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { Check, Copy, CornerDownLeft, Play, Plus, RotateCcw, Square, Terminal, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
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

/** Strip common ANSI escape sequences for plain-text copy and non-canvas fallback rendering. */
export function stripAnsi(raw: string): string {
  // eslint-disable-next-line no-control-regex
  return raw.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "");
}

const MAX_OUTPUT_CHARS = 80_000;
const MAX_TABS = 6;
const SAFE_CLI_SESSION_ID = /^[A-Za-z0-9._:@/-]{1,128}$/;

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
}

interface TerminalPaneHandle {
  clear: () => void;
  getCopyText: () => string;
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

  const containerRef = useRef<HTMLDivElement>(null);
  const outputRef = useRef<HTMLPreElement>(null);
  const xtermRef = useRef<XTerm | null>(null);
  const fitAddonRef = useRef<FitAddon | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const exitedRef = useRef(false);
  const plainBufferRef = useRef("");
  const pendingCmdRef = useRef<string | null>(tab.initialCommand);
  const lastSizeRef = useRef<{ cols: number; rows: number } | null>(null);

  sessionIdRef.current = sessionId;
  exitedRef.current = exited;

  useEffect(() => {
    onStateChange(tab.id, { sessionId, exited, error });
  }, [tab.id, sessionId, exited, error, onStateChange]);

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

    if (plainBufferRef.current) {
      term.write(plainBufferRef.current);
    }

    return () => {
      dataDisposable.dispose();
      resizeDisposable.dispose();
      term?.dispose();
      xtermRef.current = null;
      fitAddonRef.current = null;
    };
  }, [useXterm, bridge, sendResize]);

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
        setOutput("");
      },
      getCopyText: () => {
        const sel = xtermRef.current?.getSelection();
        if (sel) return sel;
        return plainBufferRef.current;
      },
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
  }, [tab.id, bridge, registerHandle]);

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
}: {
  cwd: string;
  open: boolean;
  onClose: () => void;
  resumeCommand?: string | null;
}) {
  const bridge = getDesktopTerminalBridge();
  const nextSeqRef = useRef(1);
  const [tabs, setTabs] = useState<TerminalTabSpec[]>([]);
  const [activeTabId, setActiveTabId] = useState<string>("");
  const [tabStates, setTabStates] = useState<Record<string, TerminalTabState>>({});
  const [copied, setCopied] = useState(false);
  const handlesRef = useRef<Map<string, TerminalPaneHandle>>(new Map());
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    if (!open || !bridge || !cwd) {
      setTabs([]);
      setActiveTabId("");
      setTabStates({});
      nextSeqRef.current = 1;
      return;
    }
    const firstId = "tab-1";
    nextSeqRef.current = 2;
    setTabs([{ id: firstId, title: "Shell 1", kind: "shell", initialCommand: null }]);
    setActiveTabId(firstId);
    setTabStates({});
  }, [open, bridge, cwd]);

  useEffect(() => () => {
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
  }, []);

  const handleStateChange = useCallback((tabId: string, state: TerminalTabState) => {
    setTabStates((prev) => {
      const cur = prev[tabId];
      if (cur && cur.sessionId === state.sessionId && cur.exited === state.exited && cur.error === state.error) {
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

  return (
    <section
      aria-label="工作区终端"
      className="flex h-64 shrink-0 flex-col border-t border-border bg-card/95"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/80 bg-muted/30 px-2.5 py-1 text-xs">
        <div className="flex min-w-0 items-center gap-1.5 overflow-x-auto">
          <Terminal className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <div role="tablist" aria-label="终端标签" className="flex items-center gap-1">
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
                      <span className="rounded bg-muted px-1 text-[9px] text-muted-foreground">已退出</span>
                    )}
                  </button>
                  <button
                    type="button"
                    aria-label={`关闭标签 ${tab.title}`}
                    title={`关闭 ${tab.title}`}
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
              aria-label="新建终端标签"
              title="新建终端标签"
              disabled={tabs.length >= MAX_TABS}
              onClick={handleAddTab}
              className="h-6 w-6 shrink-0"
            >
              <Plus className="h-3 w-3" aria-hidden="true" />
            </Button>
          </div>
          <span className="hidden truncate font-mono text-[11px] text-muted-foreground lg:inline" title={cwd}>
            {cwd}
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {trimmedResume && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-6 gap-1 px-2 text-[11px]"
              title={`在新标签中执行原生 CLI 接管：${trimmedResume}`}
              onClick={handleResumeNativeCli}
            >
              <Play className="h-3 w-3" aria-hidden="true" />
              接管原生 CLI
            </Button>
          )}
          {activeState?.sessionId && !activeState.exited && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px]"
              title="发送 Ctrl+C"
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
            aria-label="复制终端输出"
            className="h-6 px-1.5 text-[11px]"
            onClick={() => void handleCopy()}
          >
            {copied ? <Check className="mr-1 h-3 w-3 text-emerald-500" aria-hidden="true" /> : <Copy className="mr-1 h-3 w-3" aria-hidden="true" />}
            {copied ? "已复制" : "复制"}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="清空终端"
            className="h-6 px-1.5 text-[11px]"
            onClick={() => handlesRef.current.get(activeTabId)?.clear()}
          >
            <Trash2 className="mr-1 h-3 w-3" aria-hidden="true" />
            清屏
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
              重启
            </Button>
          )}
          <Button type="button" variant="ghost" size="icon" aria-label="关闭终端" className="h-6 w-6" onClick={onClose}>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      </div>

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
