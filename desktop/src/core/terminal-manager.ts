import { spawn, type ChildProcess } from "node:child_process";
import type { Writable } from "node:stream";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

export interface TerminalSessionInfo {
  sessionId: string;
  cwd: string;
}

export interface TerminalCallbacks {
  onData: (sessionId: string, chunk: string) => void;
  onExit: (sessionId: string, code: number | null) => void;
}

const MAX_TERMINAL_SESSIONS = 6;
export const MIN_TERMINAL_COLS = 20;
export const MAX_TERMINAL_COLS = 500;
export const MIN_TERMINAL_ROWS = 5;
export const MAX_TERMINAL_ROWS = 200;
const DEFAULT_TERMINAL_COLS = 80;
const DEFAULT_TERMINAL_ROWS = 24;

export function clampTerminalSize(cols: number, rows: number): { cols: number; rows: number } {
  const safeCols = Number.isFinite(cols) ? Math.round(cols) : DEFAULT_TERMINAL_COLS;
  const safeRows = Number.isFinite(rows) ? Math.round(rows) : DEFAULT_TERMINAL_ROWS;
  return {
    cols: Math.min(MAX_TERMINAL_COLS, Math.max(MIN_TERMINAL_COLS, safeCols)),
    rows: Math.min(MAX_TERMINAL_ROWS, Math.max(MIN_TERMINAL_ROWS, safeRows)),
  };
}

const PTY_BRIDGE_SCRIPT = `
import fcntl, os, pty, select, signal, struct, sys, termios

ctrl_fd = 3
shell = os.environ.get("SHELL") or "/bin/zsh"
pid, fd = pty.fork()
if pid == 0:
    try:
        os.close(ctrl_fd)
    except OSError:
        pass
    os.execvp(shell, [shell, "-l"])

stdin_fd = sys.stdin.fileno()
stdout_fd = sys.stdout.fileno()
ctrl_open = True
ctrl_buf = b""

def _apply_resize(cols, rows):
    try:
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
        os.kill(pid, signal.SIGWINCH)
    except OSError:
        pass

def _handle_term(_sig, _frame):
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    sys.exit(0)

signal.signal(signal.SIGTERM, _handle_term)

try:
    while True:
        watch = [fd, stdin_fd]
        if ctrl_open:
            watch.append(ctrl_fd)
        r, _, _ = select.select(watch, [], [], 0.2)
        if fd in r:
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            os.write(stdout_fd, data)
        if stdin_fd in r:
            data = os.read(stdin_fd, 4096)
            if not data:
                break
            os.write(fd, data)
        if ctrl_open and ctrl_fd in r:
            try:
                chunk = os.read(ctrl_fd, 4096)
            except OSError:
                chunk = b""
            if not chunk:
                ctrl_open = False
            else:
                ctrl_buf += chunk
                while b"\\n" in ctrl_buf:
                    line, ctrl_buf = ctrl_buf.split(b"\\n", 1)
                    parts = line.decode("ascii", errors="ignore").strip().split()
                    if len(parts) == 3 and parts[0] == "resize":
                        try:
                            c = int(parts[1])
                            r_val = int(parts[2])
                            if 20 <= c <= 500 and 5 <= r_val <= 200:
                                _apply_resize(c, r_val)
                        except ValueError:
                            pass
        done_pid, status = os.waitpid(pid, os.WNOHANG)
        if done_pid == pid:
            break
finally:
    try:
        os.close(fd)
    except OSError:
        pass
    if ctrl_open:
        try:
            os.close(ctrl_fd)
        except OSError:
            pass
`;

export function validateTerminalCwd(rawPath: string): string {
  const trimmed = String(rawPath || "").trim();
  if (!trimmed || !path.isAbsolute(trimmed)) {
    throw new Error("Terminal working directory must be an absolute path");
  }
  const resolved = fs.realpathSync(trimmed);
  const stat = fs.statSync(resolved);
  if (!stat.isDirectory()) {
    throw new Error("Terminal working directory does not exist or is not a directory");
  }
  return resolved;
}

export class DesktopTerminalManager {
  private readonly sessions = new Map<string, { proc: ChildProcess; ctrl: Writable | null; cwd: string }>();

  constructor(private readonly callbacks: TerminalCallbacks) {}

  open(rawCwd: string): TerminalSessionInfo {
    if (this.sessions.size >= MAX_TERMINAL_SESSIONS) {
      throw new Error(`Too many open terminal sessions (max ${MAX_TERMINAL_SESSIONS})`);
    }
    const cwd = validateTerminalCwd(rawCwd);
    const sessionId = `term-${crypto.randomBytes(6).toString("hex")}`;
    const env = {
      ...process.env,
      TERM: "xterm-256color",
      COLORTERM: "truecolor",
    };

    const pythonBin = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
    const proc = spawn(pythonBin, ["-u", "-c", PTY_BRIDGE_SCRIPT], {
      cwd,
      env,
      stdio: ["pipe", "pipe", "pipe", "pipe"],
    });
    const ctrl = (proc.stdio[3] as Writable | null) ?? null;

    this.sessions.set(sessionId, { proc, ctrl, cwd });

    proc.stdout?.on("data", (buf: Buffer) => {
      this.callbacks.onData(sessionId, buf.toString("utf-8"));
    });
    proc.stderr?.on("data", (buf: Buffer) => {
      this.callbacks.onData(sessionId, buf.toString("utf-8"));
    });
    proc.on("exit", (code) => {
      this.sessions.delete(sessionId);
      this.callbacks.onExit(sessionId, code);
    });
    proc.on("error", (err) => {
      this.callbacks.onData(sessionId, `\r\n[terminal error: ${err.message}]\r\n`);
      this.sessions.delete(sessionId);
      this.callbacks.onExit(sessionId, 1);
    });

    return { sessionId, cwd };
  }

  write(sessionId: string, data: string): boolean {
    const entry = this.sessions.get(sessionId);
    if (!entry || !entry.proc.stdin || entry.proc.stdin.destroyed) return false;
    entry.proc.stdin.write(data);
    return true;
  }

  resize(sessionId: string, cols: number, rows: number): boolean {
    const entry = this.sessions.get(sessionId);
    if (!entry || !entry.ctrl || entry.ctrl.destroyed) return false;
    const clamped = clampTerminalSize(cols, rows);
    try {
      entry.ctrl.write(`resize ${clamped.cols} ${clamped.rows}\n`);
      return true;
    } catch {
      return false;
    }
  }

  close(sessionId: string): boolean {
    const entry = this.sessions.get(sessionId);
    if (!entry) return false;
    this.sessions.delete(sessionId);
    try {
      entry.ctrl?.end();
    } catch {
      // Control stream already closed.
    }
    try {
      entry.proc.kill("SIGTERM");
    } catch {
      // Process already exited.
    }
    return true;
  }

  closeAll(): void {
    for (const id of [...this.sessions.keys()]) {
      this.close(id);
    }
  }

  activeCount(): number {
    return this.sessions.size;
  }
}
