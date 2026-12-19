import { execFile as nodeExecFile } from "node:child_process";
import os from "node:os";
import path from "node:path";

export type ShellExecFileFn = (
  file: string,
  args: readonly string[],
  options: { timeout: number; maxBuffer: number; env: NodeJS.ProcessEnv },
  cb: (error: Error | null, stdout: string, stderr: string) => void,
) => void;

const ALLOWED_LOGIN_SHELLS = new Set([
  "/bin/zsh",
  "/bin/bash",
  "/bin/sh",
  "/opt/homebrew/bin/zsh",
  "/opt/homebrew/bin/bash",
  "/opt/homebrew/bin/fish",
  "/usr/local/bin/zsh",
  "/usr/local/bin/bash",
  "/usr/local/bin/fish",
]);

const ENV_EXACT_ALLOWLIST = new Set([
  "PATH",
  "LANG",
  "TZ",
  "HOME",
  "USER",
  "SHELL",
  "SSH_AUTH_SOCK",
  "SSL_CERT_FILE",
  "NODE_EXTRA_CA_CERTS",
  "HTTP_PROXY",
  "HTTPS_PROXY",
  "ALL_PROXY",
  "NO_PROXY",
  "http_proxy",
  "https_proxy",
  "all_proxy",
  "no_proxy",
]);

export interface CapturedShellEnvResult {
  env: Record<string, string>;
  fallbackUsed: boolean;
  warning?: string;
}

export function isAllowedEnvKey(key: string): boolean {
  if (ENV_EXACT_ALLOWLIST.has(key)) {
    return true;
  }
  return key.startsWith("LC_");
}

export function resolveLoginShell(env: NodeJS.ProcessEnv = process.env): string {
  const candidate = env.SHELL?.trim();
  if (candidate && ALLOWED_LOGIN_SHELLS.has(candidate)) {
    return candidate;
  }
  return "/bin/zsh";
}

export function buildFallbackPath(homeDir: string = os.homedir()): string {
  const entries = [
    path.join(homeDir, ".local", "bin"),
    path.join(homeDir, ".local", "node", "bin"),
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
  ];
  return Array.from(new Set(entries)).join(":");
}

export function parseNullDelimitedEnv(raw: string): Record<string, string> {
  const parsed: Record<string, string> = {};
  for (const entry of raw.split("\0")) {
    if (!entry) continue;
    const eq = entry.indexOf("=");
    if (eq <= 0) continue;
    const key = entry.slice(0, eq);
    const val = entry.slice(eq + 1);
    if (isAllowedEnvKey(key) && !val.includes("\0")) {
      parsed[key] = val;
    }
  }
  return parsed;
}

function defaultExecFile(
  file: string,
  args: readonly string[],
  options: { timeout: number; maxBuffer: number; env: NodeJS.ProcessEnv },
  cb: (error: Error | null, stdout: string, stderr: string) => void,
): void {
  nodeExecFile(file, args, options, (err, stdout, stderr) => {
    cb(err, String(stdout ?? ""), String(stderr ?? ""));
  });
}

/**
 * Capture the user's login shell environment with a strict timeout so macOS GUI
 * launches (which start with PATH=/usr/bin:/bin:/usr/sbin:/sbin) can find
 * user-installed git/node/claude/codex CLIs and proxy settings.
 */
export async function captureLoginShellEnv(options?: {
  env?: NodeJS.ProcessEnv;
  homeDir?: string;
  timeoutMs?: number;
  execFileFn?: ShellExecFileFn;
}): Promise<CapturedShellEnvResult> {
  const baseEnv = options?.env ?? process.env;
  const homeDir = options?.homeDir ?? baseEnv.HOME ?? os.homedir();
  const timeoutMs = options?.timeoutMs ?? 3000;
  const execFileFn = options?.execFileFn ?? defaultExecFile;
  const shellBin = resolveLoginShell(baseEnv);

  const fallback: Record<string, string> = {
    HOME: homeDir,
    PATH: buildFallbackPath(homeDir),
    LANG: baseEnv.LANG || "en_US.UTF-8",
    SHELL: shellBin,
  };
  for (const [k, v] of Object.entries(baseEnv)) {
    if (typeof v === "string" && v && isAllowedEnvKey(k) && k !== "PATH") {
      fallback[k] = v;
    }
  }

  return new Promise((resolve) => {
    const args = shellBin.endsWith("/fish")
      ? ["-l", "-c", "env -0"]
      : ["-ilc", "env -0"];

    execFileFn(
      shellBin,
      args,
      {
        timeout: timeoutMs,
        maxBuffer: 512 * 1024,
        env: {
          HOME: homeDir,
          USER: baseEnv.USER || os.userInfo().username,
          SHELL: shellBin,
          TERM: "dumb",
          PATH: "/usr/bin:/bin:/usr/sbin:/sbin",
        },
      },
      (err, stdout, stderr) => {
        if (err || !stdout.trim()) {
          const reason = (stderr || err?.message || "empty output").trim();
          resolve({
            env: fallback,
            fallbackUsed: true,
            warning: `Login shell probe (${shellBin}) fell back to safe PATH: ${reason}`,
          });
          return;
        }
        const captured = parseNullDelimitedEnv(stdout);
        if (!captured.PATH) {
          resolve({
            env: fallback,
            fallbackUsed: true,
            warning: `Login shell probe (${shellBin}) returned no PATH; using safe fallback`,
          });
          return;
        }
        resolve({
          env: {
            ...fallback,
            ...captured,
            HOME: captured.HOME || homeDir,
          },
          fallbackUsed: false,
        });
      },
    );
  });
}

export function buildServeEnvironment(params: {
  capturedEnv: Record<string, string>;
  runtimeDir: string;
  homeDir?: string;
}): Record<string, string> {
  const homeDir = params.homeDir ?? params.capturedEnv.HOME ?? os.homedir();
  const pythonBin = path.join(params.runtimeDir, "python", "bin");
  const pgBin = path.join(params.runtimeDir, "postgres", "bin");

  const existingParts = (params.capturedEnv.PATH || buildFallbackPath(homeDir))
    .split(":")
    .map((p) => p.trim())
    .filter(Boolean);

  // Append bundled bins at the tail so user-installed git/claude/codex take precedence,
  // while bundled looper/pg_dump/pg_restore remain unconditionally discoverable.
  const mergedPath = Array.from(new Set([...existingParts, pythonBin, pgBin])).join(":");

  return {
    ...params.capturedEnv,
    HOME: homeDir,
    PATH: mergedPath,
    LANG: params.capturedEnv.LANG || "en_US.UTF-8",
    LC_ALL: params.capturedEnv.LC_ALL || "en_US.UTF-8",
  };
}
