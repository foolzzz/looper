import { spawn, type ChildProcess } from "node:child_process";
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

const PTY_BRIDGE_SCRIPT = `
import os, pty, select, signal, sys

shell = os.environ.get("SHELL") or "/bin/zsh"
pid, fd = pty.fork()
if pid == 0:
    os.execvp(shell, [shell, "-l"])

stdin_fd = sys.stdin.fileno()
stdout_fd = sys.stdout.fileno()

def _handle_term(_sig, _frame):
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    sys.exit(0)

signal.signal(signal.SIGTERM, _handle_term)

try:
    while True:
        r, _, _ = select.select([fd, stdin_fd], [], [], 0.2)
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
        done_pid, status = os.waitpid(pid, os.WNOHANG)
        if done_pid == pid:
            break
finally:
    try:
        os.close(fd)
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
  private readonly sessions = new Map<string, { proc: ChildProcess; cwd: string }>();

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
      stdio: ["pipe", "pipe", "pipe"],
    });

    this.sessions.set(sessionId, { proc, cwd });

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

  close(sessionId: string): boolean {
    const entry = this.sessions.get(sessionId);
    if (!entry) return false;
    this.sessions.delete(sessionId);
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
