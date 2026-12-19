import {
  execFile as nodeExecFile,
  spawn as nodeSpawn,
  type ChildProcess,
} from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import {
  directHttpRequest,
  discoverLocalServerUrl,
  readOperatorToken,
  resolveRuntimeRoot as resolveDefaultCliRuntimeRoot,
} from "./local-auth";
import {
  type CapturedShellEnvResult,
  type ShellExecFileFn,
  buildServeEnvironment,
  captureLoginShellEnv,
} from "./shell-env";
import {
  type RuntimeBundleManifest,
  STANDALONE_PG_LAUNCHD_LABEL,
  STANDALONE_SERVE_LAUNCHD_LABEL,
  type StandalonePaths,
  canEnableKeeperForRuntimeRoot,
  ensurePrivateDir,
  keeperSocketPathBytes,
  readRuntimeManifest,
  resolveStandalonePaths,
  resolveVersionedRuntimeDir,
} from "./standalone-paths";
import {
  type PgExecFileFn,
  checkAndCleanStalePostmasterPid,
  ensureInitializedPgData,
  ensureLooperDatabaseExists,
  execFileAsync,
  launchctlBootoutAndWait,
  launchctlBootstrap,
  launchctlIsLoaded,
  readPgDataMajorVersion,
  waitForPgReady,
  writeLaunchdPlist,
} from "./standalone-pg";
import {
  type AppQuitPolicy,
  DEFAULT_PG_PORT,
  DEFAULT_STANDALONE_HTTP_PORT,
  type EngineMode,
  type EngineStage,
  ISOLATED_HTTP_PORT_MAX,
  ISOLATED_HTTP_PORT_MIN,
  PG_PORT_MAX,
  PG_PORT_MIN,
  type StandaloneEngineState,
  loadStandaloneState,
  saveStandaloneState,
} from "./standalone-state";

export interface ExternalLocalProbeResult {
  cliRuntimeRoot: string;
  existsDir: boolean;
  hasConfig: boolean;
  reachable: boolean;
  url: string;
}

export interface EngineSnapshot {
  available: boolean;
  mode: EngineMode;
  stage: EngineStage;
  stageMessage: string;
  bundle: RuntimeBundleManifest | null;
  activeBundleId: string | null;
  pgPort: number;
  httpPort: number;
  pgHealthy: boolean;
  serveHealthy: boolean;
  runAtLoad: boolean;
  quitPolicy: AppQuitPolicy;
  cliSymlinksInstalled: boolean;
  activeRuntimeRoot: string;
  appSupportRoot: string;
  lastError: StandaloneEngineState["lastError"];
}

export interface InstallCliSymlinksResult {
  ok: boolean;
  installedPaths: string[];
  conflicts: string[];
  error?: string;
}

export interface StandaloneEngineOptions {
  bundledRuntimeDir: string | null;
  paths?: StandalonePaths;
  homeDir?: string;
  uid?: number;
  env?: NodeJS.ProcessEnv;
  /** False in headless smoke tests so tests never touch ~/Library/LaunchAgents. */
  useLaunchd?: boolean;
  execFileFn?: PgExecFileFn;
  shellExecFileFn?: ShellExecFileFn;
  onStateChange?: (snapshot: EngineSnapshot) => void;
}

const DEFAULT_KEEP_RUNTIMES = 2;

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

function tomlString(value: string): string {
  return JSON.stringify(value);
}

export function renderOpsConfigToml(params: {
  pgPort: number;
  pgPassword: string;
  httpPort: number;
  pgDumpPath: string;
  keeperEnabled?: boolean;
}): string {
  const dbUrl = `postgresql://looper:${encodeURIComponent(params.pgPassword)}@127.0.0.1:${params.pgPort}/looper`;
  const keeperMode = params.keeperEnabled === false ? "off" : "on";
  return [
    "# Managed by Looper Desktop Standalone.",
    "[database]",
    `url = ${tomlString(dbUrl)}`,
    "",
    "[server]",
    'host = "127.0.0.1"',
    `port = ${params.httpPort}`,
    "",
    "[backup]",
    `pg_dump = ${tomlString(params.pgDumpPath)}`,
    "",
    "[agent_host]",
    `keeper = ${tomlString(keeperMode)}`,
    "",
  ].join("\n");
}

export function redactDiagnosticsText(raw: string): string {
  return raw
    .replace(/(postgresql:\/\/[^:\s"']+:)(?:[^@\s"']+)(@)/gi, "$1[REDACTED]$2")
    .replace(/((?:password|token|secret|api_key|apiKey)\s*[:=]\s*["']?)([^\s"',}\n]+)/gi, "$1[REDACTED]")
    .replace(/(Bearer\s+)([A-Za-z0-9._~+/=-]+)/gi, "$1[REDACTED]")
    .replace(/(looper_(?:dev|op|sess)_[A-Za-z0-9_-]+)/g, "[REDACTED_TOKEN]");
}

export function isLoopbackPortFree(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.unref();
    srv.once("error", () => resolve(false));
    srv.once("listening", () => {
      srv.close(() => resolve(true));
    });
    srv.listen(port, "127.0.0.1");
  });
}

export async function pickAvailableLoopbackPort(
  startPort: number,
  endPort: number,
  checkFn: (port: number) => Promise<boolean> = isLoopbackPortFree,
): Promise<number> {
  for (let port = startPort; port <= endPort; port += 1) {
    if (await checkFn(port)) {
      return port;
    }
  }
  throw new Error(`No available loopback port found in range ${startPort}-${endPort}`);
}

export function tailFileLines(filePath: string, maxLines: number): string {
  try {
    const content = fs.readFileSync(filePath, "utf8");
    const lines = content.split(/\r?\n/);
    return lines.slice(-maxLines).join("\n");
  } catch {
    return "";
  }
}

export function pruneOldRuntimeDirs(
  runtimesDir: string,
  protectedIds: ReadonlySet<string>,
  keepCount: number = DEFAULT_KEEP_RUNTIMES,
): string[] {
  if (!fs.existsSync(runtimesDir)) {
    return [];
  }
  const entries = fs
    .readdirSync(runtimesDir, { withFileTypes: true })
    .filter((d) => d.isDirectory() && !d.name.startsWith(".staging-"))
    .map((d) => {
      const fullPath = path.join(runtimesDir, d.name);
      let mtimeMs = 0;
      try {
        mtimeMs = fs.statSync(fullPath).mtimeMs;
      } catch {
        mtimeMs = 0;
      }
      return { name: d.name, fullPath, mtimeMs };
    })
    .sort((a, b) => b.mtimeMs - a.mtimeMs);

  const kept = new Set<string>(protectedIds);
  for (const item of entries) {
    if (kept.size < Math.max(keepCount, protectedIds.size)) {
      kept.add(item.name);
    }
  }

  const removed: string[] = [];
  for (const item of entries) {
    if (!kept.has(item.name)) {
      try {
        fs.rmSync(item.fullPath, { recursive: true, force: true });
        removed.push(item.name);
      } catch {
        // Best-effort GC.
      }
    }
  }
  return removed;
}

export class StandaloneEngineManager {
  readonly paths: StandalonePaths;
  readonly bundledRuntimeDir: string | null;
  readonly bundleManifest: RuntimeBundleManifest | null;
  private readonly homeDir: string;
  private readonly uid: number;
  private readonly env: NodeJS.ProcessEnv;
  private readonly useLaunchd: boolean;
  private readonly execFileFn: PgExecFileFn;
  private readonly shellExecFileFn?: ShellExecFileFn;
  private readonly onStateChange?: (snapshot: EngineSnapshot) => void;

  private state: StandaloneEngineState;
  private stage: EngineStage = "idle";
  private stageMessage = "";
  private pgHealthy = false;
  private serveHealthy = false;
  private cachedShellEnv: CapturedShellEnvResult | null = null;
  private directPgProc: ChildProcess | null = null;
  private directServeProc: ChildProcess | null = null;

  constructor(options: StandaloneEngineOptions) {
    this.env = options.env ?? process.env;
    this.homeDir = options.homeDir ?? this.env.HOME ?? os.homedir();
    this.uid =
      options.uid ?? (typeof process.getuid === "function" ? process.getuid() : 501);
    this.paths =
      options.paths ?? resolveStandalonePaths({ homeDir: this.homeDir, env: this.env });
    this.bundledRuntimeDir = options.bundledRuntimeDir;
    this.bundleManifest = options.bundledRuntimeDir
      ? readRuntimeManifest(options.bundledRuntimeDir)
      : null;
    this.useLaunchd = options.useLaunchd ?? process.platform === "darwin";
    this.execFileFn = options.execFileFn ?? defaultExecFile;
    this.shellExecFileFn = options.shellExecFileFn;
    this.onStateChange = options.onStateChange;
    this.state = loadStandaloneState(this.paths.stateFile);
  }

  isAvailable(): boolean {
    return Boolean(this.bundledRuntimeDir && this.bundleManifest);
  }

  getState(): StandaloneEngineState {
    return { ...this.state };
  }

  getActiveLocalRuntimeRoot(): string {
    if (this.state.mode === "standalone" && this.isAvailable()) {
      return this.paths.runtimeRoot;
    }
    return resolveDefaultCliRuntimeRoot(this.env);
  }

  getSnapshot(): EngineSnapshot {
    return {
      available: this.isAvailable(),
      mode: this.state.mode,
      stage: this.stage,
      stageMessage: this.stageMessage,
      bundle: this.bundleManifest,
      activeBundleId: this.state.activeBundleId,
      pgPort: this.state.pgPort,
      httpPort: this.state.httpPort,
      pgHealthy: this.pgHealthy,
      serveHealthy: this.serveHealthy,
      runAtLoad: this.state.runAtLoad,
      quitPolicy: this.state.quitPolicy,
      cliSymlinksInstalled: this.state.cliSymlinksInstalled,
      activeRuntimeRoot: this.getActiveLocalRuntimeRoot(),
      appSupportRoot: this.paths.appSupportRoot,
      lastError: this.state.lastError,
    };
  }

  private logBootstrap(level: "INFO" | "WARN" | "ERROR", msg: string): void {
    try {
      ensurePrivateDir(this.paths.logsDir, 0o700);
      const line = `[${new Date().toISOString()}] [${level}] ${msg}\n`;
      fs.appendFileSync(this.paths.bootstrapLogFile, line, { mode: 0o600 });
    } catch {
      // Never throw on diagnostic logging.
    }
  }

  private setStage(stage: EngineStage, message: string): void {
    this.stage = stage;
    this.stageMessage = message;
    this.logBootstrap("INFO", `stage=${stage} ${message}`);
    this.onStateChange?.(this.getSnapshot());
  }

  private persistState(): void {
    ensurePrivateDir(this.paths.appSupportRoot, 0o700);
    saveStandaloneState(this.paths.stateFile, this.state);
  }

  async probeExistingExternalLocal(): Promise<ExternalLocalProbeResult> {
    this.setStage("probing_existing", "Checking for existing local ~/.looper service…");
    const cliRoot = resolveDefaultCliRuntimeRoot(this.env);
    const existsDir = fs.existsSync(cliRoot);
    const hasConfig =
      fs.existsSync(path.join(cliRoot, "server-address.json")) ||
      fs.existsSync(path.join(cliRoot, "ops.toml"));
    const url = discoverLocalServerUrl(cliRoot);

    let reachable = false;
    if (existsDir) {
      try {
        const res = await directHttpRequest({
          url: `${url}/login`,
          method: "GET",
          timeoutMs: 800,
        });
        reachable = res.statusCode >= 200 && res.statusCode < 500;
      } catch {
        reachable = false;
      }
    }

    return {
      cliRuntimeRoot: cliRoot,
      existsDir,
      hasConfig,
      reachable,
      url,
    };
  }

  setMode(mode: EngineMode, options?: { isolatedHttpPort?: boolean }): void {
    this.state.mode = mode;
    if (mode === "standalone" && options?.isolatedHttpPort && this.state.httpPort === DEFAULT_STANDALONE_HTTP_PORT) {
      this.state.httpPort = ISOLATED_HTTP_PORT_MIN;
    }
    this.persistState();
    this.onStateChange?.(this.getSnapshot());
  }

  markAwaitingModeChoice(existingUrl: string): void {
    this.setStage("awaiting_mode_choice", existingUrl);
  }

  setQuitPolicy(policy: AppQuitPolicy): void {
    this.state.quitPolicy = policy;
    this.persistState();
    this.onStateChange?.(this.getSnapshot());
  }

  async setRunAtLoad(enabled: boolean): Promise<void> {
    this.state.runAtLoad = enabled;
    this.persistState();
    if (this.state.mode === "standalone" && this.state.activeBundleId && this.useLaunchd) {
      const runtimeDir = resolveVersionedRuntimeDir(this.paths, this.state.activeBundleId);
      if (fs.existsSync(runtimeDir)) {
        await this.writeLaunchdPlistsForRuntime(runtimeDir);
      }
    }
    this.onStateChange?.(this.getSnapshot());
  }

  async syncRuntimeBundle(): Promise<{ runtimeDir: string; bundleId: string; syncedNow: boolean }> {
    if (!this.bundledRuntimeDir || !this.bundleManifest) {
      throw new Error("Standalone runtime bundle is not present inside this app build");
    }

    const bundleId = this.bundleManifest.bundleId;
    const targetDir = resolveVersionedRuntimeDir(this.paths, bundleId);
    const completeMarker = path.join(targetDir, ".complete");

    if (fs.existsSync(completeMarker)) {
      return { runtimeDir: targetDir, bundleId, syncedNow: false };
    }

    this.setStage("syncing_runtime", `Preparing embedded runtime ${bundleId}…`);
    fs.mkdirSync(this.paths.runtimesDir, { recursive: true, mode: 0o755 });

    const stagingDir = path.join(this.paths.runtimesDir, `.staging-${bundleId}-${process.pid}`);
    fs.rmSync(stagingDir, { recursive: true, force: true });

    try {
      // Fast APFS Copy-on-Write clone on macOS, falling back to Node recursive copy.
      const cpRes = await execFileAsync(
        this.execFileFn,
        "/bin/cp",
        ["-cR", this.bundledRuntimeDir, stagingDir],
        { timeout: 120_000, env: { PATH: "/usr/bin:/bin" } },
      );
      if (cpRes.err) {
        fs.rmSync(stagingDir, { recursive: true, force: true });
        fs.cpSync(this.bundledRuntimeDir, stagingDir, { recursive: true, verbatimSymlinks: true });
      }
      fs.writeFileSync(path.join(stagingDir, ".complete"), `${bundleId}\n`, "utf8");
      fs.rmSync(targetDir, { recursive: true, force: true });
      fs.renameSync(stagingDir, targetDir);
    } finally {
      if (fs.existsSync(stagingDir)) {
        fs.rmSync(stagingDir, { recursive: true, force: true });
      }
    }

    return { runtimeDir: targetDir, bundleId, syncedNow: true };
  }

  private updateCurrentSymlink(bundleId: string): void {
    const tmpLink = `${this.paths.currentRuntimeLink}.tmp.${process.pid}`;
    try {
      fs.unlinkSync(tmpLink);
    } catch {
      // Ignore if absent.
    }
    fs.symlinkSync(bundleId, tmpLink);
    fs.renameSync(tmpLink, this.paths.currentRuntimeLink);
  }

  private async getServeEnv(runtimeDir: string): Promise<Record<string, string>> {
    if (!this.cachedShellEnv) {
      this.cachedShellEnv = await captureLoginShellEnv({
        env: this.env,
        homeDir: this.homeDir,
        execFileFn: this.shellExecFileFn,
      });
      if (this.cachedShellEnv.warning) {
        this.logBootstrap("WARN", this.cachedShellEnv.warning);
      }
    }
    return buildServeEnvironment({
      capturedEnv: this.cachedShellEnv.env,
      runtimeDir,
      homeDir: this.homeDir,
    });
  }

  private async writeLaunchdPlistsForRuntime(runtimeDir: string): Promise<void> {
    const serveEnv = await this.getServeEnv(runtimeDir);
    writeLaunchdPlist(this.paths.pgPlistFile, {
      label: STANDALONE_PG_LAUNCHD_LABEL,
      programArguments: [
        path.join(runtimeDir, "postgres", "bin", "postgres"),
        "-D",
        this.paths.pgDataDir,
      ],
      stdoutPath: this.paths.postgresLogFile,
      stderrPath: this.paths.postgresLogFile,
      runAtLoad: this.state.runAtLoad,
      workingDirectory: this.paths.appSupportRoot,
    });

    writeLaunchdPlist(this.paths.servePlistFile, {
      label: STANDALONE_SERVE_LAUNCHD_LABEL,
      programArguments: [
        path.join(runtimeDir, "python", "bin", "looper"),
        "serve",
        "--config",
        this.paths.opsConfigFile,
        "--runtime-root",
        this.paths.runtimeRoot,
      ],
      environmentVariables: serveEnv,
      stdoutPath: path.join(this.paths.runtimeRoot, "logs", "serve.log"),
      stderrPath: path.join(this.paths.runtimeRoot, "logs", "serve.log"),
      runAtLoad: this.state.runAtLoad,
      workingDirectory: this.paths.appSupportRoot,
    });
  }

  private async waitForServeHealthy(httpPort: number, timeoutMs = 45_000): Promise<boolean> {
    const deadline = Date.now() + timeoutMs;
    const url = `http://127.0.0.1:${httpPort}/login`;
    while (Date.now() < deadline) {
      if (this.directServeProc && this.directServeProc.exitCode !== null) {
        return false;
      }
      try {
        const res = await directHttpRequest({ url, method: "GET", timeoutMs: 1200 });
        if (res.statusCode >= 200 && res.statusCode < 500) {
          const token = readOperatorToken(this.paths.runtimeRoot);
          if (token) {
            return true;
          }
        }
      } catch {
        // Still starting.
      }
      await new Promise((r) => setTimeout(r, 250));
    }
    return false;
  }

  async startOrUpgradeEngine(options?: { avoidDefaultHttpPort?: boolean }): Promise<EngineSnapshot> {
    if (!this.isAvailable() || !this.bundleManifest) {
      throw new Error("Standalone runtime bundle is unavailable");
    }

    const previousBundleId = this.state.activeBundleId;
    const isUpgrade =
      Boolean(previousBundleId) && previousBundleId !== this.bundleManifest.bundleId;

    try {
      ensurePrivateDir(this.paths.appSupportRoot, 0o700);
      ensurePrivateDir(this.paths.logsDir, 0o700);
      ensurePrivateDir(this.paths.runtimeRoot, 0o700);
      ensurePrivateDir(path.join(this.paths.runtimeRoot, "logs"), 0o700);

      // 1. Sync runtime bundle to versioned directory (safe against .app overwrite).
      const { runtimeDir, bundleId } = await this.syncRuntimeBundle();

      // 2. Validate PG major compatibility when pgdata already exists.
      const existingPgMajor = readPgDataMajorVersion(this.paths.pgDataDir);
      if (existingPgMajor !== null && existingPgMajor !== this.bundleManifest.postgresMajor) {
        throw new Error(
          `PostgreSQL major version mismatch: existing pgdata is PG ${existingPgMajor}, bundle carries PG ${this.bundleManifest.postgresMajor}`,
        );
      }

      // 3. Allocate ports on first standalone setup if needed.
      const pgRunningAlready = await waitForPgReady({
        runtimeDir,
        pgPort: this.state.pgPort,
        timeoutMs: 800,
        pollIntervalMs: 200,
        execFileFn: this.execFileFn,
      });
      if (!pgRunningAlready && !fs.existsSync(path.join(this.paths.pgDataDir, "PG_VERSION"))) {
        this.state.pgPort = await pickAvailableLoopbackPort(PG_PORT_MIN, PG_PORT_MAX);
      }

      if (!this.state.activeBundleId) {
        if (options?.avoidDefaultHttpPort) {
          this.state.httpPort = await pickAvailableLoopbackPort(
            ISOLATED_HTTP_PORT_MIN,
            ISOLATED_HTTP_PORT_MAX,
          );
        } else if (!(await isLoopbackPortFree(this.state.httpPort))) {
          this.state.httpPort = await pickAvailableLoopbackPort(
            ISOLATED_HTTP_PORT_MIN,
            ISOLATED_HTTP_PORT_MAX,
          );
        }
      }

      // 4. Initialize PostgreSQL data dir & config.
      this.setStage("initializing_pg", "Preparing embedded PostgreSQL database…");
      const { password } = await ensureInitializedPgData({
        runtimeDir,
        pgDataDir: this.paths.pgDataDir,
        pgPasswordFile: this.paths.pgPasswordFile,
        pgPort: this.state.pgPort,
        execFileFn: this.execFileFn,
      });

      // 5. Start PostgreSQL if not already healthy.
      this.setStage("starting_pg", `Starting embedded PostgreSQL on 127.0.0.1:${this.state.pgPort}…`);
      if (!pgRunningAlready) {
        const pidCheck = await checkAndCleanStalePostmasterPid(this.paths.pgDataDir, {
          execFileFn: this.execFileFn,
        });
        if (pidCheck.cleaned) {
          this.logBootstrap("WARN", "Removed stale postmaster.pid before PostgreSQL startup");
        }
        if (!pidCheck.livePostgresPid) {
          await this.startPostgresProcess(runtimeDir);
        }
      }

      const pgReady = await waitForPgReady({
        runtimeDir,
        pgPort: this.state.pgPort,
        timeoutMs: 20_000,
        pollIntervalMs: 200,
        execFileFn: this.execFileFn,
      });
      this.pgHealthy = pgReady;
      if (!pgReady) {
        throw new Error(`Embedded PostgreSQL did not become ready on 127.0.0.1:${this.state.pgPort}`);
      }

      await ensureLooperDatabaseExists({
        runtimeDir,
        pgPort: this.state.pgPort,
        password,
        execFileFn: this.execFileFn,
      });

      // 6. Write ops.toml (backup.pg_dump points to active versioned runtime).
      this.setStage("writing_ops_config", "Writing standalone configuration…");
      const pgDumpPath = path.join(runtimeDir, "postgres", "bin", "pg_dump");
      const keeperEnabled = canEnableKeeperForRuntimeRoot(this.paths.runtimeRoot);
      if (!keeperEnabled) {
        this.logBootstrap(
          "WARN",
          `Disabling keeper because runtimeRoot socket path exceeds 103 bytes (${keeperSocketPathBytes(this.paths.runtimeRoot)} bytes): ${this.paths.runtimeRoot}`,
        );
      }
      const opsContent = renderOpsConfigToml({
        pgPort: this.state.pgPort,
        pgPassword: password,
        httpPort: this.state.httpPort,
        pgDumpPath,
        keeperEnabled,
      });
      const opsTmp = `${this.paths.opsConfigFile}.tmp.${process.pid}.${Date.now()}`;
      fs.writeFileSync(opsTmp, opsContent, { mode: 0o600 });
      fs.renameSync(opsTmp, this.paths.opsConfigFile);
      try {
        fs.chmodSync(this.paths.opsConfigFile, 0o600);
      } catch {
        // Ignore on unsupported filesystems.
      }

      // 7. Start or hot-upgrade `looper serve`.
      const serveAlreadyHealthy = !isUpgrade && (await this.waitForServeHealthy(this.state.httpPort, 1000));
      if (!serveAlreadyHealthy) {
        this.setStage(
          isUpgrade ? "upgrading_serve" : "starting_serve",
          isUpgrade
            ? `Upgrading Looper backend to ${this.bundleManifest.looperVersion}…`
            : `Starting Looper backend on 127.0.0.1:${this.state.httpPort}…`,
        );
        await this.startServeProcess(runtimeDir);
        const healthy = await this.waitForServeHealthy(this.state.httpPort, 60_000);
        this.serveHealthy = healthy;
        if (!healthy) {
          throw new Error(
            `Looper backend did not become ready on 127.0.0.1:${this.state.httpPort}. Check serve.log.`,
          );
        }
      } else {
        this.serveHealthy = true;
      }

      // 8. Atomically flip current symlink, persist state, and GC old runtimes.
      this.updateCurrentSymlink(bundleId);
      this.state.mode = "standalone";
      this.state.activeBundleId = bundleId;
      this.state.lastBootAt = new Date().toISOString();
      this.state.lastError = null;
      this.persistState();

      const protectedIds = new Set<string>([bundleId]);
      if (previousBundleId) {
        protectedIds.add(previousBundleId);
      }
      const pruned = pruneOldRuntimeDirs(this.paths.runtimesDir, protectedIds, DEFAULT_KEEP_RUNTIMES);
      if (pruned.length > 0) {
        this.logBootstrap("INFO", `Pruned old runtimes: ${pruned.join(", ")}`);
      }

      this.setStage("ready", `Looper ${this.bundleManifest.looperVersion} ready`);
      return this.getSnapshot();
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      this.state.lastError = {
        stage: this.stage,
        code: "STANDALONE_BOOT_FAILED",
        message,
        at: new Date().toISOString(),
      };
      this.persistState();
      this.logBootstrap("ERROR", `Boot failed at stage=${this.stage}: ${message}`);
      this.setStage("failed", message);
      throw err;
    }
  }

  private async startPostgresProcess(runtimeDir: string): Promise<void> {
    if (this.useLaunchd) {
      await this.writeLaunchdPlistsForRuntime(runtimeDir);
      if (await launchctlIsLoaded(STANDALONE_PG_LAUNCHD_LABEL, this.uid, this.execFileFn)) {
        await launchctlBootoutAndWait(STANDALONE_PG_LAUNCHD_LABEL, this.uid, {
          execFileFn: this.execFileFn,
        });
      }
      await launchctlBootstrap(this.paths.pgPlistFile, this.uid, {
        execFileFn: this.execFileFn,
      });
      return;
    }

    // Direct managed child mode (used by isolated smoke tests without touching ~/Library/LaunchAgents).
    const logFd = fs.openSync(this.paths.postgresLogFile, "a", 0o600);
    try {
      const child = nodeSpawn(
        path.join(runtimeDir, "postgres", "bin", "postgres"),
        ["-D", this.paths.pgDataDir],
        {
          cwd: this.paths.appSupportRoot,
          env: {
            HOME: this.homeDir,
            PATH: "/usr/bin:/bin",
            LANG: "en_US.UTF-8",
            LC_ALL: "en_US.UTF-8",
          },
          stdio: ["ignore", logFd, logFd],
          shell: false,
        },
      );
      this.directPgProc = child;
    } finally {
      fs.closeSync(logFd);
    }
  }

  private async startServeProcess(runtimeDir: string): Promise<void> {
    if (this.useLaunchd) {
      await this.writeLaunchdPlistsForRuntime(runtimeDir);
      if (await launchctlIsLoaded(STANDALONE_SERVE_LAUNCHD_LABEL, this.uid, this.execFileFn)) {
        await launchctlBootoutAndWait(STANDALONE_SERVE_LAUNCHD_LABEL, this.uid, {
          execFileFn: this.execFileFn,
          waitTimeoutMs: 25_000,
        });
      }
      await launchctlBootstrap(this.paths.servePlistFile, this.uid, {
        execFileFn: this.execFileFn,
      });
      return;
    }

    if (this.directServeProc && !this.directServeProc.killed) {
      this.directServeProc.kill("SIGTERM");
      this.directServeProc = null;
    }
    const serveEnv = await this.getServeEnv(runtimeDir);
    const serveLogPath = path.join(this.paths.runtimeRoot, "logs", "serve.log");
    const logFd = fs.openSync(serveLogPath, "a", 0o600);
    try {
      const child = nodeSpawn(
        path.join(runtimeDir, "python", "bin", "looper"),
        [
          "serve",
          "--config",
          this.paths.opsConfigFile,
          "--runtime-root",
          this.paths.runtimeRoot,
        ],
        {
          cwd: this.paths.appSupportRoot,
          env: serveEnv,
          stdio: ["ignore", logFd, logFd],
          shell: false,
        },
      );
      this.directServeProc = child;
    } finally {
      fs.closeSync(logFd);
    }
  }

  async restartEngine(): Promise<EngineSnapshot> {
    if (!this.isAvailable()) {
      throw new Error("Standalone runtime bundle is unavailable");
    }
    if (this.useLaunchd) {
      if (await launchctlIsLoaded(STANDALONE_SERVE_LAUNCHD_LABEL, this.uid, this.execFileFn)) {
        await launchctlBootoutAndWait(STANDALONE_SERVE_LAUNCHD_LABEL, this.uid, {
          execFileFn: this.execFileFn,
          waitTimeoutMs: 25_000,
        });
      }
    } else if (this.directServeProc) {
      this.directServeProc.kill("SIGTERM");
      this.directServeProc = null;
    }
    this.serveHealthy = false;
    return this.startOrUpgradeEngine();
  }

  async stopEngine(): Promise<EngineSnapshot> {
    this.setStage("stopping", "Stopping Looper backend and embedded PostgreSQL…");
    try {
      if (this.useLaunchd) {
        if (await launchctlIsLoaded(STANDALONE_SERVE_LAUNCHD_LABEL, this.uid, this.execFileFn)) {
          await launchctlBootoutAndWait(STANDALONE_SERVE_LAUNCHD_LABEL, this.uid, {
            execFileFn: this.execFileFn,
            waitTimeoutMs: 20_000,
          });
        }
        // Gracefully stop PostgreSQL before unloading its LaunchAgent.
        const activeId = this.state.activeBundleId ?? this.bundleManifest?.bundleId;
        if (activeId) {
          const runtimeDir = resolveVersionedRuntimeDir(this.paths, activeId);
          const pgCtl = path.join(runtimeDir, "postgres", "bin", "pg_ctl");
          if (fs.existsSync(pgCtl) && fs.existsSync(path.join(this.paths.pgDataDir, "postmaster.pid"))) {
            await execFileAsync(
              this.execFileFn,
              pgCtl,
              ["-D", this.paths.pgDataDir, "-m", "fast", "stop"],
              { timeout: 15_000, env: { PATH: "/usr/bin:/bin" } },
            );
          }
        }
        if (await launchctlIsLoaded(STANDALONE_PG_LAUNCHD_LABEL, this.uid, this.execFileFn)) {
          await launchctlBootoutAndWait(STANDALONE_PG_LAUNCHD_LABEL, this.uid, {
            execFileFn: this.execFileFn,
            waitTimeoutMs: 15_000,
          });
        }
      } else {
        if (this.directServeProc) {
          this.directServeProc.kill("SIGTERM");
          this.directServeProc = null;
        }
        const activeId = this.state.activeBundleId ?? this.bundleManifest?.bundleId;
        if (activeId) {
          const runtimeDir = resolveVersionedRuntimeDir(this.paths, activeId);
          const pgCtl = path.join(runtimeDir, "postgres", "bin", "pg_ctl");
          if (fs.existsSync(pgCtl) && fs.existsSync(path.join(this.paths.pgDataDir, "postmaster.pid"))) {
            await execFileAsync(
              this.execFileFn,
              pgCtl,
              ["-D", this.paths.pgDataDir, "-m", "fast", "stop"],
              { timeout: 15_000, env: { PATH: "/usr/bin:/bin" } },
            );
          }
        }
        if (this.directPgProc) {
          this.directPgProc.kill("SIGTERM");
          this.directPgProc = null;
        }
      }
      this.serveHealthy = false;
      this.pgHealthy = false;
      this.setStage("stopped", "Standalone engine stopped");
      return this.getSnapshot();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      this.logBootstrap("ERROR", `stopEngine failed: ${msg}`);
      this.setStage("failed", msg);
      throw err;
    }
  }

  installCliSymlinks(options?: {
    targetBinDir?: string;
    force?: boolean;
  }): InstallCliSymlinksResult {
    const binDir = options?.targetBinDir ?? path.join(this.homeDir, ".local", "bin");
    const force = options?.force === true;
    const currentBin = path.join(this.paths.currentRuntimeLink, "python", "bin");
    if (!fs.existsSync(path.join(currentBin, "looper"))) {
      return {
        ok: false,
        installedPaths: [],
        conflicts: [],
        error: "Standalone runtime is not initialized yet",
      };
    }

    fs.mkdirSync(binDir, { recursive: true, mode: 0o755 });
    const conflicts: string[] = [];
    const commands = ["looper", "loopercli"] as const;

    for (const cmd of commands) {
      const dest = path.join(binDir, cmd);
      try {
        const stat = fs.lstatSync(dest);
        const pointsInsideStandalone =
          stat.isSymbolicLink() &&
          path.resolve(binDir, fs.readlinkSync(dest)).startsWith(this.paths.runtimesDir);
        if (!pointsInsideStandalone && !force) {
          conflicts.push(dest);
        }
      } catch {
        // Does not exist — safe to install.
      }
    }

    if (conflicts.length > 0) {
      return {
        ok: false,
        installedPaths: [],
        conflicts,
        error: `Existing CLI binaries found: ${conflicts.join(", ")}`,
      };
    }

    const installedPaths: string[] = [];
    for (const cmd of commands) {
      const dest = path.join(binDir, cmd);
      const src = path.join(currentBin, cmd);
      try {
        fs.unlinkSync(dest);
      } catch {
        // Ignore if absent.
      }
      fs.symlinkSync(src, dest);
      installedPaths.push(dest);
    }

    this.state.cliSymlinksInstalled = true;
    this.persistState();
    this.onStateChange?.(this.getSnapshot());
    return { ok: true, installedPaths, conflicts: [] };
  }

  async exportSanitizedDiagnostics(destZipPath: string): Promise<{ ok: boolean; path: string; error?: string }> {
    const stagingDir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-diag-"));
    try {
      const writeText = (name: string, text: string) => {
        fs.writeFileSync(path.join(stagingDir, name), redactDiagnosticsText(text), "utf8");
      };

      writeText("engine-state.json", JSON.stringify(this.getSnapshot(), null, 2) + "\n");
      if (fs.existsSync(this.paths.opsConfigFile)) {
        writeText("ops.toml", fs.readFileSync(this.paths.opsConfigFile, "utf8"));
      }
      if (this.bundleManifest) {
        writeText("manifest.json", JSON.stringify(this.bundleManifest, null, 2) + "\n");
      }
      writeText("bootstrap.log", tailFileLines(this.paths.bootstrapLogFile, 2000));
      writeText("postgres.log", tailFileLines(this.paths.postgresLogFile, 2000));
      writeText(
        "serve.log",
        tailFileLines(path.join(this.paths.runtimeRoot, "logs", "serve.log"), 2000),
      );

      // Run `looper doctor` best-effort if runtime exists.
      const activeId = this.state.activeBundleId ?? this.bundleManifest?.bundleId;
      if (activeId) {
        const looperBin = path.join(
          resolveVersionedRuntimeDir(this.paths, activeId),
          "python",
          "bin",
          "looper",
        );
        if (fs.existsSync(looperBin) && fs.existsSync(this.paths.opsConfigFile)) {
          const docRes = await execFileAsync(
            this.execFileFn,
            looperBin,
            ["doctor", "--config", this.paths.opsConfigFile, "--runtime-root", this.paths.runtimeRoot],
            { timeout: 15_000, env: { HOME: this.homeDir, PATH: "/usr/bin:/bin" } },
          );
          writeText("doctor.txt", `${docRes.stdout}\n${docRes.stderr}`.trim() + "\n");
        }
      }

      fs.mkdirSync(path.dirname(destZipPath), { recursive: true });
      const zipRes = await execFileAsync(
        this.execFileFn,
        "/usr/bin/ditto",
        ["-c", "-k", "--keepParent", stagingDir, destZipPath],
        { timeout: 20_000, env: { PATH: "/usr/bin:/bin" } },
      );
      if (zipRes.err) {
        return {
          ok: false,
          path: destZipPath,
          error: (zipRes.stderr || zipRes.err.message).trim(),
        };
      }
      return { ok: true, path: destZipPath };
    } catch (err) {
      return {
        ok: false,
        path: destZipPath,
        error: err instanceof Error ? err.message : String(err),
      };
    } finally {
      fs.rmSync(stagingDir, { recursive: true, force: true });
    }
  }
}
