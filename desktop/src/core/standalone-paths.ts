import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const STANDALONE_PG_LAUNCHD_LABEL = "com.looper.standalone.postgres";
export const STANDALONE_SERVE_LAUNCHD_LABEL = "com.looper.standalone.serve";
export const KEEPER_SOCKET_PATH_MAX = 103;

/**
 * Mirror `looper/agents/serve.py`'s keeper socket length check:
 * `len((runtime_root / ".local/runs/reviewer-000000000000/keeper.sock").encode()) <= 103`.
 */
export function keeperSocketPathBytes(runtimeRoot: string): number {
  const sample = path.join(
    path.resolve(runtimeRoot),
    ".local",
    "runs",
    "reviewer-000000000000",
    "keeper.sock",
  );
  return Buffer.byteLength(sample, "utf8");
}

export function canEnableKeeperForRuntimeRoot(runtimeRoot: string): boolean {
  return keeperSocketPathBytes(runtimeRoot) <= KEEPER_SOCKET_PATH_MAX;
}

export interface RuntimeBundleManifest {
  schemaVersion: 1;
  bundleId: string;
  looperVersion: string;
  pythonVersion: string;
  postgresVersion: string;
  postgresMajor: number;
  arch: string;
  builtAt: string;
  contentSha256: string;
}

export interface StandalonePaths {
  /** Root directory under ~/Library/Application Support/Looper (never nested inside runtimeRoot). */
  appSupportRoot: string;
  stateFile: string;
  opsConfigFile: string;
  pgPasswordFile: string;
  /** Versioned runtime installs (outside runtimeRoot so Seatbelt never denies reading Python). */
  runtimesDir: string;
  currentRuntimeLink: string;
  /** PostgreSQL data directory (mode 0700, sibling to runtimeRoot). */
  pgDataDir: string;
  /** Passed as --runtime-root / LOOPER_RUNTIME_ROOT to `looper serve`. */
  runtimeRoot: string;
  logsDir: string;
  bootstrapLogFile: string;
  postgresLogFile: string;
  launchAgentsDir: string;
  pgPlistFile: string;
  servePlistFile: string;
}

export interface ResolveStandalonePathsOptions {
  homeDir?: string;
  appSupportRoot?: string;
  runtimeRoot?: string;
  env?: NodeJS.ProcessEnv;
}

export function resolveStandalonePaths(options?: ResolveStandalonePathsOptions): StandalonePaths {
  const env = options?.env ?? process.env;
  const homeDir = options?.homeDir ?? env.HOME ?? os.homedir();
  const explicitRoot = options?.appSupportRoot ?? env.LOOPER_STANDALONE_HOME?.trim();
  const appSupportRoot = explicitRoot
    ? path.resolve(explicitRoot)
    : path.join(homeDir, "Library", "Application Support", "Looper");
  const explicitRuntimeRoot =
    options?.runtimeRoot ?? env.LOOPER_STANDALONE_RUNTIME_ROOT?.trim();
  // Keep runtimeRoot short (~/.looper-app) so Unix domain sockets for keeper
  // stay comfortably within macOS's 103-byte sun_path limit while remaining
  // completely isolated from ~/.looper and sibling to runtimes/ & pgdata/.
  const runtimeRoot = explicitRuntimeRoot
    ? path.resolve(explicitRuntimeRoot)
    : path.join(homeDir, ".looper-app");
  const runtimesDir = path.join(appSupportRoot, "runtimes");
  const logsDir = path.join(appSupportRoot, "logs");
  const launchAgentsDir = path.join(homeDir, "Library", "LaunchAgents");

  return {
    appSupportRoot,
    stateFile: path.join(appSupportRoot, "engine-state.json"),
    opsConfigFile: path.join(appSupportRoot, "ops.toml"),
    pgPasswordFile: path.join(appSupportRoot, "pg-password"),
    runtimesDir,
    currentRuntimeLink: path.join(runtimesDir, "current"),
    pgDataDir: path.join(appSupportRoot, "pgdata"),
    runtimeRoot,
    logsDir,
    bootstrapLogFile: path.join(logsDir, "bootstrap.log"),
    postgresLogFile: path.join(logsDir, "postgres.log"),
    launchAgentsDir,
    pgPlistFile: path.join(launchAgentsDir, `${STANDALONE_PG_LAUNCHD_LABEL}.plist`),
    servePlistFile: path.join(launchAgentsDir, `${STANDALONE_SERVE_LAUNCHD_LABEL}.plist`),
  };
}

export function resolveVersionedRuntimeDir(paths: StandalonePaths, bundleId: string): string {
  const safeId = bundleId.trim();
  if (!safeId || safeId.includes("/") || safeId.includes("\\") || safeId === "." || safeId === "..") {
    throw new Error(`Invalid bundleId: ${JSON.stringify(bundleId)}`);
  }
  return path.join(paths.runtimesDir, safeId);
}

export function readRuntimeManifest(bundleDir: string): RuntimeBundleManifest | null {
  const manifestPath = path.join(bundleDir, "manifest.json");
  try {
    const raw = fs.readFileSync(manifestPath, "utf8");
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (
      parsed.schemaVersion !== 1 ||
      typeof parsed.bundleId !== "string" ||
      !parsed.bundleId.trim() ||
      typeof parsed.looperVersion !== "string" ||
      typeof parsed.pythonVersion !== "string" ||
      typeof parsed.postgresVersion !== "string" ||
      typeof parsed.postgresMajor !== "number" ||
      !Number.isInteger(parsed.postgresMajor) ||
      typeof parsed.arch !== "string" ||
      typeof parsed.builtAt !== "string" ||
      typeof parsed.contentSha256 !== "string"
    ) {
      return null;
    }
    return {
      schemaVersion: 1,
      bundleId: parsed.bundleId.trim(),
      looperVersion: parsed.looperVersion,
      pythonVersion: parsed.pythonVersion,
      postgresVersion: parsed.postgresVersion,
      postgresMajor: parsed.postgresMajor,
      arch: parsed.arch,
      builtAt: parsed.builtAt,
      contentSha256: parsed.contentSha256,
    };
  } catch {
    return null;
  }
}

export function locateBundledRuntimeDir(options?: {
  resourcesPath?: string;
  devFallbackDir?: string;
  env?: NodeJS.ProcessEnv;
  existsFn?: (p: string) => boolean;
}): string | null {
  const env = options?.env ?? process.env;
  const existsFn = options?.existsFn ?? fs.existsSync;
  const candidates: string[] = [];

  const envOverride = env.LOOPER_STANDALONE_BUNDLE_DIR?.trim();
  if (envOverride) {
    candidates.push(path.resolve(envOverride));
  }
  if (options?.resourcesPath) {
    candidates.push(path.join(options.resourcesPath, "runtime-bundle"));
  }
  if (options?.devFallbackDir) {
    candidates.push(path.resolve(options.devFallbackDir));
  }

  for (const candidate of candidates) {
    if (existsFn(path.join(candidate, "manifest.json"))) {
      return candidate;
    }
  }
  return null;
}

export function isRunningFromReadOnlyVolume(execPath: string): boolean {
  const normalized = path.resolve(execPath);
  return (
    normalized.startsWith("/Volumes/") ||
    normalized.includes("/AppTranslocation/")
  );
}

export function ensurePrivateDir(dirPath: string, mode = 0o700): void {
  fs.mkdirSync(dirPath, { recursive: true, mode });
  try {
    fs.chmodSync(dirPath, mode);
  } catch {
    // Ignore on filesystems that do not support chmod.
  }
}
