import {
  execFile as nodeExecFile,
  spawn as nodeSpawn,
  type ChildProcess,
  type SpawnOptions,
} from "node:child_process";
import fs from "node:fs";
import { type ExecFileWithOutput, locateLooperBinary } from "./local-service";

export interface DesktopServiceStatus {
  running: boolean;
  socket?: string;
  code?: string;
  holderSessionId?: string | null;
  accessibilityTrusted?: boolean;
  screenRecordingTrusted?: boolean;
  error?: string;
}

export interface DesktopServiceActionResult {
  ok: boolean;
  running: boolean;
  plistPath?: string;
  readyLatencyMs?: number;
  error?: string;
}

export interface DesktopDoctorCheck {
  name: string;
  status: "ok" | "warn" | "fail";
  detail: string;
  remediation?: string | null;
}

export interface DesktopDoctorReport {
  ok: boolean;
  platform?: string;
  label?: string;
  socket?: string;
  checks: DesktopDoctorCheck[];
  error?: string;
}

export type SpawnDetachedFn = (
  file: string,
  args: readonly string[],
  options: SpawnOptions,
) => Pick<ChildProcess, "pid" | "unref" | "kill" | "on" | "once">;

export interface DesktopServiceManagerOptions {
  env?: NodeJS.ProcessEnv;
  existsFn?: (p: string) => boolean;
  execFileFn?: ExecFileWithOutput;
  spawnFn?: SpawnDetachedFn;
  pollDelayMs?: number;
  startPollAttempts?: number;
}

function defaultExecFile(
  file: string,
  args: readonly string[],
  opts: { timeout: number; env: NodeJS.ProcessEnv },
  cb: (error: Error | null, stdout: string, stderr: string) => void,
): void {
  nodeExecFile(file, args, opts, (err, stdout, stderr) => {
    cb(err, String(stdout ?? ""), String(stderr ?? ""));
  });
}

function sleep(ms: number): Promise<void> {
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function parseDesktopServiceStatusOutput(
  stdout: string,
  stderr: string,
  error: Error | null,
): DesktopServiceStatus {
  const trimmed = stdout.trim();
  if (trimmed) {
    try {
      const parsed = JSON.parse(trimmed) as Record<string, unknown>;
      if (typeof parsed.running === "boolean") {
        const health =
          parsed.health && typeof parsed.health === "object"
            ? (parsed.health as Record<string, unknown>)
            : null;
        return {
          running: parsed.running,
          socket: typeof parsed.socket === "string" ? parsed.socket : undefined,
          code: typeof parsed.code === "string" ? parsed.code : undefined,
          holderSessionId:
            typeof parsed.holder_session_id === "string" || parsed.holder_session_id === null
              ? (parsed.holder_session_id as string | null)
              : undefined,
          accessibilityTrusted:
            health && typeof health.accessibility_trusted === "boolean"
              ? health.accessibility_trusted
              : undefined,
          screenRecordingTrusted:
            health && typeof health.screen_recording_trusted === "boolean"
              ? health.screen_recording_trusted
              : undefined,
        };
      }
    } catch {
      // Fall through to plain-text / error handling.
    }
  }
  const msg = (stderr || (error ? error.message : "")).trim();
  return {
    running: false,
    error: msg || undefined,
  };
}

export function parseDesktopDoctorOutput(
  stdout: string,
  stderr: string,
  error: Error | null,
): DesktopDoctorReport {
  const trimmed = stdout.trim();
  if (trimmed) {
    try {
      const parsed = JSON.parse(trimmed) as Record<string, unknown>;
      if (typeof parsed.ok === "boolean" && Array.isArray(parsed.checks)) {
        const checks: DesktopDoctorCheck[] = [];
        for (const item of parsed.checks) {
          if (item && typeof item === "object") {
            const rec = item as Record<string, unknown>;
            const rawStatus = rec.status;
            const status =
              rawStatus === "ok" || rawStatus === "warn" || rawStatus === "fail"
                ? rawStatus
                : "fail";
            checks.push({
              name: typeof rec.name === "string" ? rec.name : "unknown",
              status,
              detail: typeof rec.detail === "string" ? rec.detail : "",
              remediation:
                typeof rec.remediation === "string" || rec.remediation === null
                  ? (rec.remediation as string | null)
                  : undefined,
            });
          }
        }
        return {
          ok: parsed.ok,
          platform: typeof parsed.platform === "string" ? parsed.platform : undefined,
          label: typeof parsed.label === "string" ? parsed.label : undefined,
          socket: typeof parsed.socket === "string" ? parsed.socket : undefined,
          checks,
        };
      }
    } catch {
      // Fall through to error return.
    }
  }
  const msg = (stderr || (error ? error.message : "")).trim();
  return {
    ok: false,
    checks: [],
    error: msg || "desktop doctor failed",
  };
}

/**
 * Manages the local `looper desktop-service` daemon strictly via `execFile` / `spawn(..., { shell: false })`
 * with zero shell interpolation.
 */
export class DesktopServiceManager {
  private readonly env: NodeJS.ProcessEnv;
  private readonly existsFn: (p: string) => boolean;
  private readonly execFileFn: ExecFileWithOutput;
  private readonly spawnFn: SpawnDetachedFn;
  private readonly pollDelayMs: number;
  private readonly startPollAttempts: number;
  private spawnedChild: Pick<ChildProcess, "pid" | "unref" | "kill" | "on" | "once"> | null = null;

  constructor(options?: DesktopServiceManagerOptions) {
    this.env = options?.env ?? process.env;
    this.existsFn = options?.existsFn ?? fs.existsSync;
    this.execFileFn = options?.execFileFn ?? defaultExecFile;
    this.spawnFn = options?.spawnFn ?? ((file, args, opts) => nodeSpawn(file, args, opts));
    this.pollDelayMs = options?.pollDelayMs ?? 250;
    this.startPollAttempts = Math.max(1, options?.startPollAttempts ?? 6);
  }

  private resolveBinary(): string {
    return locateLooperBinary(this.env, this.existsFn);
  }

  private execCli(args: readonly string[]): Promise<{ err: Error | null; stdout: string; stderr: string }> {
    const bin = this.resolveBinary();
    return new Promise((resolve) => {
      this.execFileFn(bin, args, { timeout: 10_000, env: this.env }, (err, stdout, stderr) => {
        resolve({ err, stdout: String(stdout ?? ""), stderr: String(stderr ?? "") });
      });
    });
  }

  async status(): Promise<DesktopServiceStatus> {
    const { err, stdout, stderr } = await this.execCli(["desktop-service", "status", "--json"]);
    return parseDesktopServiceStatusOutput(stdout, stderr, err);
  }

  async start(): Promise<DesktopServiceActionResult> {
    const initial = await this.status();
    if (initial.running) {
      return { ok: true, running: true };
    }

    const bin = this.resolveBinary();
    let spawnError: string | null = null;
    try {
      const child = this.spawnFn(bin, ["desktop-service", "serve"], {
        detached: true,
        stdio: "ignore",
        shell: false,
        env: this.env,
      });
      this.spawnedChild = child;
      child.once?.("error", (err: Error) => {
        spawnError = err.message;
        if (this.spawnedChild === child) {
          this.spawnedChild = null;
        }
      });
      child.once?.("exit", () => {
        if (this.spawnedChild === child) {
          this.spawnedChild = null;
        }
      });
      child.unref?.();
    } catch (err) {
      return {
        ok: false,
        running: false,
        error: err instanceof Error ? err.message : String(err),
      };
    }

    for (let attempt = 0; attempt < this.startPollAttempts; attempt += 1) {
      await sleep(this.pollDelayMs);
      if (spawnError) {
        return { ok: false, running: false, error: spawnError };
      }
      const next = await this.status();
      if (next.running) {
        return { ok: true, running: true };
      }
    }

    const finalStatus = await this.status();
    return {
      ok: finalStatus.running,
      running: finalStatus.running,
      error: finalStatus.running ? undefined : finalStatus.error || "桌面控制服务启动超时，请检查本地 looper CLI",
    };
  }

  async stop(): Promise<DesktopServiceActionResult> {
    const { err, stdout, stderr } = await this.execCli(["desktop-service", "stop", "--json"]);

    if (this.spawnedChild) {
      const child = this.spawnedChild;
      this.spawnedChild = null;
      try {
        child.kill?.("SIGTERM");
      } catch {
        // Already exited.
      }
    }

    let stopReportedOk = !err;
    if (stdout.trim()) {
      try {
        const parsed = JSON.parse(stdout.trim()) as Record<string, unknown>;
        if (parsed.daemon_signaled === true || parsed.lease_revoked === true || parsed.stop_code === "ok") {
          stopReportedOk = true;
        }
      } catch {
        // Ignore parse failure; rely on status check below.
      }
    }

    const after = await this.status();
    const ok = !after.running || stopReportedOk;
    return {
      ok,
      running: after.running,
      error: ok ? undefined : (stderr || (err ? err.message : "") || after.error || "停止桌面控制服务失败").trim(),
    };
  }

  async doctor(): Promise<DesktopDoctorReport> {
    const { err, stdout, stderr } = await this.execCli(["desktop", "doctor", "--json"]);
    return parseDesktopDoctorOutput(stdout, stderr, err);
  }

  async installAgent(): Promise<DesktopServiceActionResult> {
    const { err, stdout, stderr } = await this.execCli(["desktop", "install-agent", "--json"]);
    let parsed: Record<string, unknown> | null = null;
    if (stdout.trim()) {
      try {
        parsed = JSON.parse(stdout.trim()) as Record<string, unknown>;
      } catch {
        parsed = null;
      }
    }
    const ok = parsed ? parsed.ok === true : !err;
    const plistPath = parsed && typeof parsed.plist_path === "string" ? parsed.plist_path : undefined;
    const status = await this.status();
    const errMsg =
      (parsed && typeof parsed.error === "string" ? parsed.error : "") ||
      stderr ||
      (err ? err.message : "");
    return {
      ok,
      running: status.running,
      plistPath,
      error: ok ? undefined : errMsg.trim() || "安装桌面控制 LaunchAgent 失败",
    };
  }

  async uninstallAgent(): Promise<DesktopServiceActionResult> {
    const { err, stdout, stderr } = await this.execCli(["desktop", "uninstall-agent", "--json"]);
    let parsed: Record<string, unknown> | null = null;
    if (stdout.trim()) {
      try {
        parsed = JSON.parse(stdout.trim()) as Record<string, unknown>;
      } catch {
        parsed = null;
      }
    }
    const ok = parsed ? parsed.ok === true : !err;
    const status = await this.status();
    const errMsg =
      (parsed && typeof parsed.error === "string" ? parsed.error : "") ||
      stderr ||
      (err ? err.message : "");
    return {
      ok,
      running: status.running,
      error: ok ? undefined : errMsg.trim() || "卸载桌面控制 LaunchAgent 失败",
    };
  }

  async restart(): Promise<DesktopServiceActionResult> {
    const { err, stdout, stderr } = await this.execCli(["desktop", "restart", "--json"]);
    let parsed: Record<string, unknown> | null = null;
    if (stdout.trim()) {
      try {
        parsed = JSON.parse(stdout.trim()) as Record<string, unknown>;
      } catch {
        parsed = null;
      }
    }
    const ok = parsed ? parsed.ok === true : !err;
    const socketReady = parsed ? parsed.socket_ready === true : ok;
    const readyLatencyMs =
      parsed && typeof parsed.ready_latency_ms === "number" ? parsed.ready_latency_ms : undefined;
    const errMsg =
      (parsed && typeof parsed.error === "string" ? parsed.error : "") ||
      stderr ||
      (err ? err.message : "");
    return {
      ok,
      running: socketReady,
      readyLatencyMs,
      error: ok ? undefined : errMsg.trim() || "重启桌面控制服务失败",
    };
  }
}
