import { useEffect, useRef, useState } from "react";
import { CornerDownLeft, RotateCcw, Square, Terminal, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";

export interface DesktopTerminalBridge {
  open: (cwd: string) => Promise<{ ok: boolean; sessionId?: string; cwd?: string; error?: string }>;
  write: (sessionId: string, data: string) => Promise<boolean>;
  close: (sessionId: string) => Promise<boolean>;
  onData: (cb: (event: { sessionId: string; data: string }) => void) => () => void;
  onExit: (cb: (event: { sessionId: string; code: number | null }) => void) => () => void;
}

export function getDesktopTerminalBridge(): DesktopTerminalBridge | null {
  const desktop = (window as unknown as { looperDesktop?: { terminal?: DesktopTerminalBridge } }).looperDesktop;
  return desktop?.terminal ?? null;
}

/** Strip common ANSI escape sequences so PTY output renders cleanly without external terminal deps. */
export function stripAnsi(raw: string): string {
  // eslint-disable-next-line no-control-regex
  return raw.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "");
}

const MAX_OUTPUT_CHARS = 80_000;

export function WorkTerminalDrawer({
  cwd,
  open,
  onClose,
}: {
  cwd: string;
  open: boolean;
  onClose: () => void;
}) {
  const bridge = getDesktopTerminalBridge();
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [output, setOutput] = useState("");
  const [error, setError] = useState("");
  const [exited, setExited] = useState(false);
  const [command, setCommand] = useState("");
  const [restartToken, setRestartToken] = useState(0);
  const outputRef = useRef<HTMLPreElement>(null);

  useEffect(() => {
    if (!open || !bridge || !cwd) return;
    let active = true;
    let openedId: string | null = null;
    setError("");
    setExited(false);
    setOutput("");

    const unsubData = bridge.onData((ev) => {
      if (!active || ev.sessionId !== openedId) return;
      setOutput((prev) => {
        const next = prev + stripAnsi(ev.data);
        return next.length > MAX_OUTPUT_CHARS ? next.slice(-MAX_OUTPUT_CHARS) : next;
      });
    });
    const unsubExit = bridge.onExit((ev) => {
      if (!active || ev.sessionId !== openedId) return;
      setExited(true);
    });

    bridge.open(cwd).then((res) => {
      if (!active) {
        if (res.ok && res.sessionId) void bridge.close(res.sessionId);
        return;
      }
      if (!res.ok || !res.sessionId) {
        setError(res.error || "无法启动本地终端");
        return;
      }
      openedId = res.sessionId;
      setSessionId(res.sessionId);
    }).catch((err: unknown) => {
      if (active) setError(err instanceof Error ? err.message : String(err));
    });

    return () => {
      active = false;
      unsubData();
      unsubExit();
      if (openedId) void bridge.close(openedId);
      setSessionId(null);
    };
  }, [open, bridge, cwd, restartToken]);

  useEffect(() => {
    const el = outputRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [output]);

  if (!open || !bridge) return null;

  const sendLine = (e: React.FormEvent) => {
    e.preventDefault();
    if (!sessionId || exited) return;
    void bridge.write(sessionId, `${command}\n`);
    setCommand("");
  };

  return (
    <section
      aria-label="工作区终端"
      className="flex h-64 shrink-0 flex-col border-t border-border bg-card/95"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/80 bg-muted/30 px-3 py-1.5 text-xs">
        <div className="flex min-w-0 items-center gap-2">
          <Terminal className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <span className="font-medium text-foreground">工作区终端</span>
          <span className="truncate font-mono text-[11px] text-muted-foreground" title={cwd}>{cwd}</span>
          {exited && <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">已退出</span>}
        </div>
        <div className="flex items-center gap-1">
          {sessionId && !exited && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px]"
              title="发送 Ctrl+C"
              onClick={() => void bridge.write(sessionId, "\x03")}
            >
              <Square className="mr-1 h-3 w-3" aria-hidden="true" />
              Ctrl+C
            </Button>
          )}
          <Button type="button" variant="ghost" size="sm" className="h-6 px-1.5 text-[11px]" onClick={() => setOutput("")}>
            <Trash2 className="mr-1 h-3 w-3" aria-hidden="true" />
            清屏
          </Button>
          {exited && (
            <Button type="button" variant="ghost" size="sm" className="h-6 px-1.5 text-[11px]" onClick={() => setRestartToken((n) => n + 1)}>
              <RotateCcw className="mr-1 h-3 w-3" aria-hidden="true" />
              重启
            </Button>
          )}
          <Button type="button" variant="ghost" size="icon" aria-label="关闭终端" className="h-6 w-6" onClick={onClose}>
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      </div>

      {error ? (
        <p role="alert" className="p-3 text-xs text-destructive">{error}</p>
      ) : (
        <pre
          ref={outputRef}
          className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-all bg-background/80 px-3 py-2 font-mono text-xs leading-5 text-foreground/90"
        >
          {output || "正在连接终端…"}
        </pre>
      )}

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
    </section>
  );
}
