import { execFile as nodeExecFile } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { resolveRuntimeRoot } from "./local-auth";

export type LocalServiceAction = "start" | "restart" | "status";

const ALLOWED_ACTIONS = new Set<LocalServiceAction>(["start", "restart", "status"]);

export function resolveServeLogPath(runtimeRoot: string = resolveRuntimeRoot()): string {
  return path.join(runtimeRoot, "logs", "serve.log");
}

export function locateLooperBinary(
  env: NodeJS.ProcessEnv = process.env,
  existsFn: (p: string) => boolean = fs.existsSync,
): string {
  const explicit = env.LOOPER_BIN?.trim();
  if (explicit && existsFn(explicit)) {
    return explicit;
  }
  const candidates = [
    path.join(os.homedir(), ".local", "bin", "looper"),
    "/opt/homebrew/bin/looper",
    "/usr/local/bin/looper",
  ];
  for (const candidate of candidates) {
    if (existsFn(candidate)) {
      return candidate;
    }
  }
  return "looper";
}

export type ExecFileWithOutput = (
  file: string,
  args: readonly string[],
  options: { timeout: number; env: NodeJS.ProcessEnv },
  callback: (error: Error | null, stdout: string, stderr: string) => void,
) => void;

export async function runLooperServiceAction(
  action: LocalServiceAction,
  options?: {
    env?: NodeJS.ProcessEnv;
    existsFn?: (p: string) => boolean;
    execFileFn?: ExecFileWithOutput;
  },
): Promise<{ ok: boolean; stdout: string; stderr: string }> {
  if (!ALLOWED_ACTIONS.has(action)) {
    throw new Error(`Unsupported looper service action: ${String(action)}`);
  }
  const env = options?.env ?? process.env;
  const bin = locateLooperBinary(env, options?.existsFn);
  const execFileFn: ExecFileWithOutput =
    options?.execFileFn ??
    ((file, args, opts, cb) => {
      nodeExecFile(file, args, opts, (err, stdout, stderr) => {
        cb(err, String(stdout ?? ""), String(stderr ?? ""));
      });
    });

  return new Promise((resolve) => {
    execFileFn(bin, ["service", action], { timeout: 25_000, env }, (err, stdout, stderr) => {
      resolve({
        ok: !err,
        stdout: stdout.trim(),
        stderr: (stderr || (err ? err.message : "")).trim(),
      });
    });
  });
}
