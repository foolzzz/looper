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
  error?: string;
}

export interface DesktopDoctorCheck {
  id: string;
  status: string;
  ok: boolean;
  detail: string;
  remediation?: string | null;
}

export interface DesktopDoctorReport {
  ok: boolean;
  label?: string;
  socket?: string;
  plistPath?: string;
  checks: DesktopDoctorCheck[];
  remediation: string[];
  error?: string;
}

export interface DesktopAgentActionResult {
  ok: boolean;
  installed?: boolean;
  loaded?: boolean;
  restarted?: boolean;
  ready?: boolean;
  plistPath?: string;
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
            checks.push({
              id: typeof rec.id === "string" ? rec.id : "unknown",
              status: typeof rec.status === "string" ? rec.status : "fail",
              ok: Boolean(rec.ok),
              detail: typeof rec.detail === "string" ? rec.detail : "",
              remediation:
                typeof rec.remediation === "string" || rec.remediation === null
                  ? (rec.remediation as string | null)
                  : undefined,
            });
          }
        }
        const remediation = Array.isArray(parsed.remediation)
          ? parsed.remediation.filter((x): x is string => typeof x === "string")
          : [];
        return {
          ok: parsed.ok,
          label: typeof parsed.label === "string" ? parsed.label : undefined,
          socket: typeof parsed.socket === "string" ? parsed.socket : undefined,
          plistPath: typeof parsed.plist_path === "string" ? parsed.plist_path : undefined,
          checks,
          remediation,
        };
      }
    } catch {
      // Fall through to plain-text / error handling.
    }
  }
  const msg = (stderr || (error ? error.message : "")).trim();
  return {
    ok: false,
    checks: [],
    remediation: [],
    error: msg || undefined,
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

  async installAgent(opts?: { noLoad?: boolean }): Promise<DesktopAgentActionResult> {
    const args = ["desktop", "install-agent", "--json"];
    if (opts?.noLoad) {
      args.push("--no-load");
    }
    const { err, stdout, stderr } = await this.execCli(args);
    return this.parseAgentActionResult(stdout, stderr, err);
  }

  async uninstallAgent(): Promise<DesktopAgentActionResult> {
    const { err, stdout, stderr } = await this.execCli(["desktop", "uninstall-agent", "--json"]);
    return this.parseAgentActionResult(stdout, stderr, err);
  }

  async restart(): Promise<DesktopAgentActionResult> {
    const { err, stdout, stderr } = await this.execCli(["desktop", "restart", "--json"]);
    return this.parseAgentActionResult(stdout, stderr, err);
  }

  private parseAgentActionResult(
    stdout: string,
    stderr: string,
    error: Error | null,
  ): DesktopAgentActionResult {
    const trimmed = stdout.trim();
    if (trimmed) {
      try {
        const parsed = JSON.parse(trimmed) as Record<string, unknown>;
        if (typeof parsed.ok === "boolean") {
          return {
            ok: parsed.ok,
            installed: typeof parsed.installed === "boolean" ? parsed.installed : undefined,
            loaded: typeof parsed.loaded === "boolean" ? parsed.loaded : undefined,
            restarted: typeof parsed.restarted === "boolean" ? parsed.restarted : undefined,
            ready: typeof parsed.ready === "boolean" ? parsed.ready : undefined,
            plistPath: typeof parsed.plist_path === "string" ? parsed.plist_path : undefined,
            error: typeof parsed.error === "string" ? parsed.error : undefined,
          };
        }
      } catch {
        // Fall through to error string.
      }
    }
    const msg = (stderr || (error ? error.message : "")).trim();
    return {
      ok: false,
      error: msg || undefined,
    };
  }
}
