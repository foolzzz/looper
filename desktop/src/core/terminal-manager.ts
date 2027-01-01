import { spawn, type ChildProcess } from "node:child_process";
import type { Writable } from "node:stream";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

export interface TerminalSessionInfo {
  sessionId: string;
  cwd: string;
  key?: string;
  reused?: boolean;
  buffer?: string;
  remoteHost?: string;
}

export interface TerminalOpenOptions {
  /** Logical keep-alive key (e.g. taskId or `cwd:<path>`) for reusing an existing live PTY. */
  key?: string;
  /** Reuse an existing live session matching `key` and `cwd` when available (default: true). */
  reuse?: boolean;
}

export interface RemoteSshTerminalOptions {
  sshHost: string;
  remoteWorkdir: string;
  key?: string;
  reuse?: boolean;
  /** Optional explicit allowlist of registered ssh_host entries (fail-closed when provided). */
  allowedSshHosts?: readonly string[];
  /** Optional custom ssh binary path for testing or portability (defaults to `ssh`). */
  sshBin?: string;
}

export interface TerminalManagerOptions {
  maxSessions?: number;
  maxReplayBufferChars?: number;
  shell?: string;
}

export interface TerminalCallbacks {
  onData: (sessionId: string, chunk: string) => void;
  onExit: (sessionId: string, code: number | null) => void;
}

export const MAX_TERMINAL_SESSIONS = 6;
export const MAX_TERMINAL_REPLAY_CHARS = 80_000;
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

const SSH_HOST_RE = /^[A-Za-z0-9][A-Za-z0-9._:@-]{0,252}$/;
const SAFE_REMOTE_ENV_KEYS = new Set([
  "PATH",
  "HOME",
  "USER",
  "LOGNAME",
  "SSH_AUTH_SOCK",
  "LANG",
  "TERM",
  "COLORTERM",
]);

export function validateSshHost(
  rawHost: string,
  allowedSshHosts?: readonly string[],
): string {
  const host = String(rawHost || "").trim();
  if (!host || host.startsWith("-") || !SSH_HOST_RE.test(host)) {
    throw new Error("Invalid SSH host: expected hostname or user@host without leading '-' or spaces");
  }
  if (allowedSshHosts && allowedSshHosts.length > 0) {
    const allowSet = new Set(allowedSshHosts.map((h) => h.trim()).filter(Boolean));
    if (!allowSet.has(host)) {
      throw new Error(`SSH host '${host}' is not in the registered execution host allowlist`);
    }
  }
  return host;
}

export function validateRemoteWorkdir(rawPath: string): string {
  const dir = String(rawPath || "").trim();
  if (!dir || (!dir.startsWith("/") && !dir.startsWith("~"))) {
    throw new Error("Remote working directory must be an absolute or home-relative path");
  }
  if (/[\0\r\n]/.test(dir)) {
    throw new Error("Remote working directory contains invalid control characters");
  }
  return dir;
}

export function buildSafeRemoteSshEnv(
  baseEnv: NodeJS.ProcessEnv = process.env,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(baseEnv)) {
    if (typeof value !== "string") continue;
    if (SAFE_REMOTE_ENV_KEYS.has(key) || key.startsWith("LC_")) {
      out[key] = value;
    }
  }
  out.TERM = "xterm-256color";
  out.COLORTERM = "truecolor";
  return out;
}

function buildSshPtyBridgeScript(sshBin: string, sshArgs: string[]): string {
  const argvJson = JSON.stringify([sshBin, ...sshArgs]);
  return `
import fcntl, json, os, pty, select, signal, struct, sys, termios

ctrl_fd = 3
argv = json.loads(${JSON.stringify(argvJson)})
pid, fd = pty.fork()
if pid == 0:
    try:
        os.close(ctrl_fd)
    except OSError:
        pass
    os.execvp(argv[0], argv)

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
}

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

interface ManagedTerminalSession {
  sessionId: string;
  proc: ChildProcess;
  ctrl: Writable | null;
  cwd: string;
  key?: string;
  remoteHost?: string;
  buffer: string;
  lastUsedAt: number;
  exitNotified: boolean;
}

export class DesktopTerminalManager {
  private readonly sessions = new Map<string, ManagedTerminalSession>();
  private readonly maxSessions: number;
  private readonly maxReplayBufferChars: number;
  private readonly shellOverride?: string;

  constructor(
    private readonly callbacks: TerminalCallbacks,
    options: TerminalManagerOptions = {},
  ) {
    const maxRaw = options.maxSessions;
    this.maxSessions =
      typeof maxRaw === "number" && Number.isFinite(maxRaw) && maxRaw >= 1
        ? Math.floor(maxRaw)
        : MAX_TERMINAL_SESSIONS;
    const bufRaw = options.maxReplayBufferChars;
    this.maxReplayBufferChars =
      typeof bufRaw === "number" && Number.isFinite(bufRaw) && bufRaw >= 0
        ? Math.floor(bufRaw)
        : MAX_TERMINAL_REPLAY_CHARS;
    this.shellOverride = options.shell?.trim() || undefined;
  }

  private promote(sessionId: string): ManagedTerminalSession | undefined {
    const entry = this.sessions.get(sessionId);
    if (!entry) return undefined;
    entry.lastUsedAt = Date.now();
    this.sessions.delete(sessionId);
    this.sessions.set(sessionId, entry);
    return entry;
  }

  private appendBuffer(entry: ManagedTerminalSession, chunk: string): void {
    if (this.maxReplayBufferChars <= 0 || !chunk) return;
    const next = entry.buffer + chunk;
    entry.buffer =
      next.length > this.maxReplayBufferChars
        ? next.slice(-this.maxReplayBufferChars)
        : next;
  }

  private notifyExitOnce(entry: ManagedTerminalSession, code: number | null): void {
    if (entry.exitNotified) return;
    entry.exitNotified = true;
    this.callbacks.onExit(entry.sessionId, code);
  }

  private terminateEntry(entry: ManagedTerminalSession, notifyExit: boolean): void {
    this.sessions.delete(entry.sessionId);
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
    if (notifyExit) {
      this.notifyExitOnce(entry, null);
    }
  }

  findByKey(rawKey: string): TerminalSessionInfo | null {
    const key = rawKey.trim();
    if (!key) return null;
    for (const entry of this.sessions.values()) {
      if (entry.key === key) {
        return {
          sessionId: entry.sessionId,
          cwd: entry.cwd,
          key: entry.key,
          reused: true,
          buffer: entry.buffer,
        };
      }
    }
    return null;
  }

  getBuffer(sessionId: string): string {
    return this.sessions.get(sessionId)?.buffer ?? "";
  }

  listSessions(): TerminalSessionInfo[] {
    return [...this.sessions.values()].map((entry) => ({
      sessionId: entry.sessionId,
      cwd: entry.cwd,
      ...(entry.key ? { key: entry.key } : {}),
    }));
  }

  open(rawCwd: string, options: TerminalOpenOptions = {}): TerminalSessionInfo {
    const cwd = validateTerminalCwd(rawCwd);
    const key = options.key?.trim() || undefined;
    const reuse = options.reuse !== false;

    if (key && reuse) {
      for (const existing of this.sessions.values()) {
        if (existing.key === key && existing.cwd === cwd) {
          this.promote(existing.sessionId);
          return {
            sessionId: existing.sessionId,
            cwd: existing.cwd,
            key: existing.key,
            reused: true,
            buffer: existing.buffer,
          };
        }
      }
    }

    // Evict least-recently-used live sessions when pool reaches capacity.
    while (this.sessions.size >= this.maxSessions) {
      const oldestKey = this.sessions.keys().next().value;
      if (!oldestKey) break;
      const oldest = this.sessions.get(oldestKey);
      if (!oldest) {
        this.sessions.delete(oldestKey);
        continue;
      }
      this.terminateEntry(oldest, true);
    }

    const sessionId = `term-${crypto.randomBytes(6).toString("hex")}`;
    const env = {
      ...process.env,
      ...(this.shellOverride ? { SHELL: this.shellOverride } : {}),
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

    const entry: ManagedTerminalSession = {
      sessionId,
      proc,
      ctrl,
      cwd,
      key,
      buffer: "",
      lastUsedAt: Date.now(),
      exitNotified: false,
    };
    this.sessions.set(sessionId, entry);

    proc.stdout?.on("data", (buf: Buffer) => {
      const chunk = buf.toString("utf-8");
      this.appendBuffer(entry, chunk);
      this.callbacks.onData(sessionId, chunk);
    });
    proc.stderr?.on("data", (buf: Buffer) => {
      const chunk = buf.toString("utf-8");
      this.appendBuffer(entry, chunk);
      this.callbacks.onData(sessionId, chunk);
    });
    proc.on("exit", (code) => {
      this.sessions.delete(sessionId);
      this.notifyExitOnce(entry, code);
    });
    proc.on("error", (err) => {
      const msg = `\r\n[terminal error: ${err.message}]\r\n`;
      this.appendBuffer(entry, msg);
      this.callbacks.onData(sessionId, msg);
      this.sessions.delete(sessionId);
      this.notifyExitOnce(entry, 1);
    });

    return { sessionId, cwd, ...(key ? { key } : {}), reused: false, buffer: "" };
  }

  openRemoteSsh(options: RemoteSshTerminalOptions): TerminalSessionInfo {
    const sshHost = validateSshHost(options.sshHost, options.allowedSshHosts);
    const remoteWorkdir = validateRemoteWorkdir(options.remoteWorkdir);
    const key = options.key?.trim() || undefined;
    const reuse = options.reuse !== false;

    if (key && reuse) {
      for (const existing of this.sessions.values()) {
        if (
          existing.key === key &&
          existing.remoteHost === sshHost &&
          existing.cwd === remoteWorkdir
        ) {
          this.promote(existing.sessionId);
          return {
            sessionId: existing.sessionId,
            cwd: existing.cwd,
            key: existing.key,
            remoteHost: existing.remoteHost,
            reused: true,
            buffer: existing.buffer,
          };
        }
      }
    }

    while (this.sessions.size >= this.maxSessions) {
      const oldestKey = this.sessions.keys().next().value;
      if (!oldestKey) break;
      const oldest = this.sessions.get(oldestKey);
      if (!oldest) {
        this.sessions.delete(oldestKey);
        continue;
      }
      this.terminateEntry(oldest, true);
    }

    const sessionId = `term-ssh-${crypto.randomBytes(6).toString("hex")}`;
    const env = buildSafeRemoteSshEnv(process.env);
    const sshBin = options.sshBin?.trim() || "ssh";
    // Pass remoteWorkdir via POSIX single-quote escaping inside the remote login shell command.
    const quotedDir = `'${remoteWorkdir.replace(/'/g, "'\\''")}'`;
    const sshArgs = [
      "-tt",
      "-o",
      "BatchMode=yes",
      "-o",
      "ConnectTimeout=10",
      "--",
      sshHost,
      `cd ${quotedDir} && exec "\${SHELL:-/bin/sh}" -l`,
    ];

    const pythonBin = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
    const bridgeScript = buildSshPtyBridgeScript(sshBin, sshArgs);
    const proc = spawn(pythonBin, ["-u", "-c", bridgeScript], {
      env,
      stdio: ["pipe", "pipe", "pipe", "pipe"],
    });
    const ctrl = (proc.stdio[3] as Writable | null) ?? null;

    const entry: ManagedTerminalSession = {
      sessionId,
      proc,
      ctrl,
      cwd: remoteWorkdir,
      key,
      remoteHost: sshHost,
      buffer: "",
      lastUsedAt: Date.now(),
      exitNotified: false,
    };
    this.sessions.set(sessionId, entry);

    proc.stdout?.on("data", (buf: Buffer) => {
      const chunk = buf.toString("utf-8");
      this.appendBuffer(entry, chunk);
      this.callbacks.onData(sessionId, chunk);
    });
    proc.stderr?.on("data", (buf: Buffer) => {
      const chunk = buf.toString("utf-8");
      this.appendBuffer(entry, chunk);
      this.callbacks.onData(sessionId, chunk);
    });
    proc.on("exit", (code) => {
      this.sessions.delete(sessionId);
      this.notifyExitOnce(entry, code);
    });
    proc.on("error", (err) => {
      const msg = `\r\n[remote terminal error: ${err.message}]\r\n`;
      this.appendBuffer(entry, msg);
      this.callbacks.onData(sessionId, msg);
      this.sessions.delete(sessionId);
      this.notifyExitOnce(entry, 1);
    });

    return {
      sessionId,
      cwd: remoteWorkdir,
      ...(key ? { key } : {}),
      remoteHost: sshHost,
      reused: false,
      buffer: "",
    };
  }

  touch(sessionId: string): boolean {
    return Boolean(this.promote(sessionId));
  }

  write(sessionId: string, data: string): boolean {
    const entry = this.promote(sessionId);
    if (!entry || !entry.proc.stdin || entry.proc.stdin.destroyed) return false;
    entry.proc.stdin.write(data);
    return true;
  }

  resize(sessionId: string, cols: number, rows: number): boolean {
    const entry = this.promote(sessionId);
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
    this.terminateEntry(entry, false);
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
