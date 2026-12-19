import { execFile as nodeExecFile } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import { ensurePrivateDir } from "./standalone-paths";

export type PgExecFileFn = (
  file: string,
  args: readonly string[],
  options: { timeout: number; env: NodeJS.ProcessEnv },
  cb: (error: Error | null, stdout: string, stderr: string) => void,
) => void;

export interface LaunchdPlistSpec {
  label: string;
  programArguments: string[];
  environmentVariables?: Record<string, string>;
  stdoutPath: string;
  stderrPath: string;
  runAtLoad: boolean;
  workingDirectory?: string;
}

function defaultExecFile(
  file: string,
  args: readonly string[],
  options: { timeout: number; env: NodeJS.ProcessEnv },
  cb: (error: Error | null, stdout: string, stderr: string) => void,
): void {
  nodeExecFile(file, args, options, (err, stdout, stderr) => {
    cb(err, String(stdout ?? ""), String(stderr ?? ""));
  });
}

export function execFileAsync(
  execFileFn: PgExecFileFn,
  file: string,
  args: readonly string[],
  options: { timeout: number; env: NodeJS.ProcessEnv },
): Promise<{ err: Error | null; stdout: string; stderr: string }> {
  return new Promise((resolve) => {
    execFileFn(file, args, options, (err, stdout, stderr) => {
      resolve({ err, stdout: String(stdout ?? ""), stderr: String(stderr ?? "") });
    });
  });
}

function xmlEscape(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&apos;");
}

export function renderLaunchdPlist(spec: LaunchdPlistSpec): string {
  const argsXml = spec.programArguments
    .map((arg) => `      <string>${xmlEscape(arg)}</string>`)
    .join("\n");

  const envEntries = Object.entries(spec.environmentVariables ?? {})
    .filter(([, v]) => typeof v === "string")
    .sort(([a], [b]) => a.localeCompare(b));

  const envXml =
    envEntries.length > 0
      ? [
          "    <key>EnvironmentVariables</key>",
          "    <dict>",
          ...envEntries.map(
            ([k, v]) => `      <key>${xmlEscape(k)}</key>\n      <string>${xmlEscape(v)}</string>`,
          ),
          "    </dict>",
        ].join("\n")
      : "";

  const workDirXml = spec.workingDirectory
    ? `    <key>WorkingDirectory</key>\n    <string>${xmlEscape(spec.workingDirectory)}</string>`
    : "";

  const sections = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
    '<plist version="1.0">',
    "  <dict>",
    `    <key>Label</key>`,
    `    <string>${xmlEscape(spec.label)}</string>`,
    "    <key>ProgramArguments</key>",
    "    <array>",
    argsXml,
    "    </array>",
    "    <key>KeepAlive</key>",
    "    <dict>",
    "      <key>SuccessfulExit</key>",
    "      <false/>",
    "    </dict>",
    "    <key>RunAtLoad</key>",
    spec.runAtLoad ? "    <true/>" : "    <false/>",
    "    <key>ProcessType</key>",
    "    <string>Background</string>",
    `    <key>StandardOutPath</key>`,
    `    <string>${xmlEscape(spec.stdoutPath)}</string>`,
    `    <key>StandardErrorPath</key>`,
    `    <string>${xmlEscape(spec.stderrPath)}</string>`,
    workDirXml,
    envXml,
    "  </dict>",
    "</plist>",
    "",
  ].filter(Boolean);

  return sections.join("\n");
}

export function writeLaunchdPlist(plistPath: string, spec: LaunchdPlistSpec): void {
  fs.mkdirSync(path.dirname(plistPath), { recursive: true });
  const tmp = `${plistPath}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmp, renderLaunchdPlist(spec), { mode: 0o600 });
  fs.renameSync(tmp, plistPath);
  try {
    fs.chmodSync(plistPath, 0o600);
  } catch {
    // Ignore on filesystems without chmod.
  }
}

export function ensurePgPassword(pgPasswordFile: string): string {
  try {
    const stat = fs.lstatSync(pgPasswordFile);
    if (!stat.isSymbolicLink() && stat.isFile()) {
      const existing = fs.readFileSync(pgPasswordFile, "utf8").trim();
      if (existing.length >= 32) {
        return existing;
      }
    }
  } catch {
    // File does not exist yet.
  }

  fs.mkdirSync(path.dirname(pgPasswordFile), { recursive: true });
  const generated = crypto.randomBytes(32).toString("hex");
  const tmp = `${pgPasswordFile}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmp, `${generated}\n`, { mode: 0o600 });
  fs.renameSync(tmp, pgPasswordFile);
  try {
    fs.chmodSync(pgPasswordFile, 0o600);
  } catch {
    // Ignore on filesystems without chmod.
  }
  return generated;
}

export function renderPgHbaConf(): string {
  return [
    "# Managed by Looper Desktop Standalone — loopback TCP scram-sha-256 only.",
    "host all looper 127.0.0.1/32 scram-sha-256",
    "host all looper ::1/128 scram-sha-256",
    "",
  ].join("\n");
}

export function renderPostgresqlAutoConf(port: number): string {
  if (!Number.isInteger(port) || port <= 0 || port > 65535) {
    throw new Error(`Invalid PostgreSQL port: ${String(port)}`);
  }
  return [
    "# Managed by Looper Desktop Standalone.",
    "listen_addresses = '127.0.0.1'",
    `port = ${port}`,
    "unix_socket_directories = ''",
    "max_connections = 64",
    "shared_buffers = '64MB'",
    "max_wal_size = '512MB'",
    "log_min_messages = warning",
    "",
  ].join("\n");
}

export function readPgDataMajorVersion(pgDataDir: string): number | null {
  try {
    const raw = fs.readFileSync(path.join(pgDataDir, "PG_VERSION"), "utf8").trim();
    const major = Number.parseInt(raw, 10);
    return Number.isInteger(major) && major > 0 ? major : null;
  } catch {
    return null;
  }
}

export interface StalePidCheckResult {
  hadPidFile: boolean;
  cleaned: boolean;
  livePostgresPid: number | null;
}

export async function checkAndCleanStalePostmasterPid(
  pgDataDir: string,
  options?: {
    execFileFn?: PgExecFileFn;
    isPidAliveFn?: (pid: number) => boolean;
  },
): Promise<StalePidCheckResult> {
  const pidFile = path.join(pgDataDir, "postmaster.pid");
  if (!fs.existsSync(pidFile)) {
    return { hadPidFile: false, cleaned: false, livePostgresPid: null };
  }

  let pid = -1;
  try {
    const firstLine = fs.readFileSync(pidFile, "utf8").split(/\r?\n/, 1)[0]?.trim() ?? "";
    pid = Number.parseInt(firstLine, 10);
  } catch {
    pid = -1;
  }

  const isPidAlive =
    options?.isPidAliveFn ??
    ((targetPid: number): boolean => {
      try {
        process.kill(targetPid, 0);
        return true;
      } catch (err) {
        return (err as NodeJS.ErrnoException)?.code === "EPERM";
      }
    });

  if (!Number.isInteger(pid) || pid <= 0 || !isPidAlive(pid)) {
    try {
      fs.unlinkSync(pidFile);
    } catch {
      // Ignore race if removed concurrently.
    }
    return { hadPidFile: true, cleaned: true, livePostgresPid: null };
  }

  // Verify the live PID actually belongs to postgres (guards against PID reuse after reboot).
  const execFileFn = options?.execFileFn ?? defaultExecFile;
  const psRes = await execFileAsync(execFileFn, "/bin/ps", ["-p", String(pid), "-o", "comm="], {
    timeout: 3000,
    env: { PATH: "/usr/bin:/bin" },
  });
  const comm = psRes.stdout.trim().toLowerCase();
  if (!psRes.err && comm && (comm.endsWith("postgres") || comm.includes("postgres"))) {
    return { hadPidFile: true, cleaned: false, livePostgresPid: pid };
  }

  try {
    fs.unlinkSync(pidFile);
  } catch {
    // Ignore race.
  }
  return { hadPidFile: true, cleaned: true, livePostgresPid: null };
}

export async function ensureInitializedPgData(params: {
  runtimeDir: string;
  pgDataDir: string;
  pgPasswordFile: string;
  pgPort: number;
  execFileFn?: PgExecFileFn;
}): Promise<{ initializedNow: boolean; password: string }> {
  const execFileFn = params.execFileFn ?? defaultExecFile;
  const password = ensurePgPassword(params.pgPasswordFile);
  const pgVersionFile = path.join(params.pgDataDir, "PG_VERSION");

  let initializedNow = false;
  if (!fs.existsSync(pgVersionFile)) {
    ensurePrivateDir(path.dirname(params.pgDataDir), 0o700);
    if (fs.existsSync(params.pgDataDir)) {
      const entries = fs.readdirSync(params.pgDataDir);
      if (entries.length === 0) {
        fs.rmdirSync(params.pgDataDir);
      }
    }
    const initdbBin = path.join(params.runtimeDir, "postgres", "bin", "initdb");
    const initRes = await execFileAsync(
      execFileFn,
      initdbBin,
      [
        "-D",
        params.pgDataDir,
        "-U",
        "looper",
        "--encoding=UTF8",
        "--auth=scram-sha-256",
        `--pwfile=${params.pgPasswordFile}`,
        "--no-instructions",
      ],
      {
        timeout: 60_000,
        env: {
          HOME: process.env.HOME ?? "",
          PATH: "/usr/bin:/bin",
          LANG: "en_US.UTF-8",
          LC_ALL: "en_US.UTF-8",
        },
      },
    );
    if (initRes.err) {
      throw new Error(
        `Embedded PostgreSQL initdb failed: ${(initRes.stderr || initRes.stdout || initRes.err.message).trim()}`,
      );
    }
    initializedNow = true;
  }

  ensurePrivateDir(params.pgDataDir, 0o700);
  fs.writeFileSync(path.join(params.pgDataDir, "pg_hba.conf"), renderPgHbaConf(), { mode: 0o600 });
  fs.writeFileSync(
    path.join(params.pgDataDir, "postgresql.auto.conf"),
    renderPostgresqlAutoConf(params.pgPort),
    { mode: 0o600 },
  );

  return { initializedNow, password };
}

function checkTcpLoopbackOpen(port: number, timeoutMs = 400): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: "127.0.0.1", port });
    let settled = false;
    const finish = (ok: boolean) => {
      if (settled) return;
      settled = true;
      socket.destroy();
      resolve(ok);
    };
    socket.setTimeout(timeoutMs);
    socket.once("connect", () => finish(true));
    socket.once("timeout", () => finish(false));
    socket.once("error", () => finish(false));
  });
}

export async function waitForPgReady(params: {
  runtimeDir: string;
  pgPort: number;
  timeoutMs?: number;
  pollIntervalMs?: number;
  execFileFn?: PgExecFileFn;
  useTcpPrecheck?: boolean;
}): Promise<boolean> {
  const execFileFn = params.execFileFn ?? defaultExecFile;
  const useTcpPrecheck = params.useTcpPrecheck ?? execFileFn === defaultExecFile;
  const pgIsReadyBin = path.join(params.runtimeDir, "postgres", "bin", "pg_isready");
  const timeoutMs = params.timeoutMs ?? 20_000;
  const pollIntervalMs = params.pollIntervalMs ?? 200;
  const deadline = Date.now() + timeoutMs;

  while (Date.now() < deadline) {
    if (useTcpPrecheck) {
      const tcpOpen = await checkTcpLoopbackOpen(params.pgPort, 400);
      if (!tcpOpen) {
        await new Promise((r) => setTimeout(r, pollIntervalMs));
        continue;
      }
    }
    const remaining = Math.max(5_000, deadline - Date.now());
    const res = await execFileAsync(
      execFileFn,
      pgIsReadyBin,
      ["-h", "127.0.0.1", "-p", String(params.pgPort), "-U", "looper"],
      { timeout: Math.min(15_000, remaining), env: { PATH: "/usr/bin:/bin" } },
    );
    if (!res.err) {
      return true;
    }
    await new Promise((r) => setTimeout(r, pollIntervalMs));
  }
  return false;
}

export async function ensureLooperDatabaseExists(params: {
  runtimeDir: string;
  pgPort: number;
  password: string;
  dbName?: string;
  execFileFn?: PgExecFileFn;
}): Promise<void> {
  const execFileFn = params.execFileFn ?? defaultExecFile;
  const dbName = params.dbName ?? "looper";
  if (!/^[a-z][a-z0-9_]{0,62}$/.test(dbName)) {
    throw new Error(`Invalid database name: ${dbName}`);
  }
  const psqlBin = path.join(params.runtimeDir, "postgres", "bin", "psql");
  const env: NodeJS.ProcessEnv = {
    PATH: "/usr/bin:/bin",
    PGPASSWORD: params.password,
  };
  const check = await execFileAsync(
    execFileFn,
    psqlBin,
    [
      "-h",
      "127.0.0.1",
      "-p",
      String(params.pgPort),
      "-U",
      "looper",
      "-d",
      "postgres",
      "-tAc",
      `SELECT 1 FROM pg_database WHERE datname = '${dbName}'`,
    ],
    { timeout: 10_000, env },
  );
  if (check.err) {
    throw new Error(
      `Failed to query PostgreSQL databases: ${(check.stderr || check.err.message).trim()}`,
    );
  }
  if (check.stdout.trim() === "1") {
    return;
  }

  const create = await execFileAsync(
    execFileFn,
    psqlBin,
    [
      "-h",
      "127.0.0.1",
      "-p",
      String(params.pgPort),
      "-U",
      "looper",
      "-d",
      "postgres",
      "-v",
      "ON_ERROR_STOP=1",
      "-c",
      `CREATE DATABASE "${dbName}" OWNER "looper"`,
    ],
    { timeout: 15_000, env },
  );
  if (create.err) {
    throw new Error(
      `Failed to create database "${dbName}": ${(create.stderr || create.err.message).trim()}`,
    );
  }
}

export async function launchctlIsLoaded(
  label: string,
  uid: number,
  execFileFn: PgExecFileFn = defaultExecFile,
): Promise<boolean> {
  const res = await execFileAsync(execFileFn, "/bin/launchctl", ["print", `gui/${uid}/${label}`], {
    timeout: 5000,
    env: { PATH: "/usr/bin:/bin" },
  });
  return !res.err;
}

export async function launchctlBootoutAndWait(
  label: string,
  uid: number,
  options?: { execFileFn?: PgExecFileFn; waitTimeoutMs?: number },
): Promise<void> {
  const execFileFn = options?.execFileFn ?? defaultExecFile;
  const target = `gui/${uid}/${label}`;
  await execFileAsync(execFileFn, "/bin/launchctl", ["bootout", target], {
    timeout: 10_000,
    env: { PATH: "/usr/bin:/bin" },
  });

  const deadline = Date.now() + (options?.waitTimeoutMs ?? 10_000);
  while (Date.now() < deadline) {
    const loaded = await launchctlIsLoaded(label, uid, execFileFn);
    if (!loaded) {
      return;
    }
    await new Promise((r) => setTimeout(r, 150));
  }
}

export async function launchctlBootstrap(
  plistPath: string,
  uid: number,
  options?: { execFileFn?: PgExecFileFn; attempts?: number },
): Promise<void> {
  const execFileFn = options?.execFileFn ?? defaultExecFile;
  const attempts = Math.max(1, options?.attempts ?? 4);
  let lastError = "";
  for (let i = 0; i < attempts; i += 1) {
    const res = await execFileAsync(
      execFileFn,
      "/bin/launchctl",
      ["bootstrap", `gui/${uid}`, plistPath],
      { timeout: 10_000, env: { PATH: "/usr/bin:/bin" } },
    );
    if (!res.err) {
      return;
    }
    lastError = (res.stderr || res.stdout || res.err.message).trim();
    await new Promise((r) => setTimeout(r, 250 * (i + 1)));
  }
  throw new Error(`launchctl bootstrap gui/${uid} ${plistPath} failed: ${lastError}`);
}
