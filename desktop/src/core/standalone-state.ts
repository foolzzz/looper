import fs from "node:fs";
import path from "node:path";

export type EngineMode = "unconfigured" | "standalone" | "external_local";
export type AppQuitPolicy = "ask" | "keep_running" | "stop_engine";

export type EngineStage =
  | "idle"
  | "probing_existing"
  | "awaiting_mode_choice"
  | "syncing_runtime"
  | "initializing_pg"
  | "starting_pg"
  | "writing_ops_config"
  | "starting_serve"
  | "upgrading_serve"
  | "ready"
  | "stopping"
  | "stopped"
  | "failed";

export interface EngineLastError {
  stage: EngineStage;
  code: string;
  message: string;
  at: string;
}

export interface StandaloneEngineState {
  version: 1;
  mode: EngineMode;
  activeBundleId: string | null;
  pgPort: number;
  httpPort: number;
  runAtLoad: boolean;
  quitPolicy: AppQuitPolicy;
  cliSymlinksInstalled: boolean;
  lastBootAt: string | null;
  lastError: EngineLastError | null;
}

export const DEFAULT_PG_PORT = 54877;
export const PG_PORT_MIN = 54877;
export const PG_PORT_MAX = 54920;

export const DEFAULT_STANDALONE_HTTP_PORT = 8767;
export const ISOLATED_HTTP_PORT_MIN = 18767;
export const ISOLATED_HTTP_PORT_MAX = 18799;

const VALID_MODES = new Set<EngineMode>(["unconfigured", "standalone", "external_local"]);
const VALID_QUIT_POLICIES = new Set<AppQuitPolicy>(["ask", "keep_running", "stop_engine"]);

export function defaultStandaloneState(): StandaloneEngineState {
  return {
    version: 1,
    mode: "unconfigured",
    activeBundleId: null,
    pgPort: DEFAULT_PG_PORT,
    httpPort: DEFAULT_STANDALONE_HTTP_PORT,
    runAtLoad: true,
    quitPolicy: "ask",
    cliSymlinksInstalled: false,
    lastBootAt: null,
    lastError: null,
  };
}

function isValidPort(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v) && v > 0 && v <= 65535;
}

export function loadStandaloneState(stateFile: string): StandaloneEngineState {
  const defaults = defaultStandaloneState();
  try {
    const raw = fs.readFileSync(stateFile, "utf8");
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    const mode = VALID_MODES.has(parsed.mode as EngineMode)
      ? (parsed.mode as EngineMode)
      : defaults.mode;
    const quitPolicy = VALID_QUIT_POLICIES.has(parsed.quitPolicy as AppQuitPolicy)
      ? (parsed.quitPolicy as AppQuitPolicy)
      : defaults.quitPolicy;
    const lastError =
      parsed.lastError &&
      typeof parsed.lastError === "object" &&
      typeof (parsed.lastError as Record<string, unknown>).stage === "string" &&
      typeof (parsed.lastError as Record<string, unknown>).code === "string" &&
      typeof (parsed.lastError as Record<string, unknown>).message === "string" &&
      typeof (parsed.lastError as Record<string, unknown>).at === "string"
        ? (parsed.lastError as EngineLastError)
        : null;

    return {
      version: 1,
      mode,
      activeBundleId:
        typeof parsed.activeBundleId === "string" && parsed.activeBundleId.trim()
          ? parsed.activeBundleId.trim()
          : null,
      pgPort: isValidPort(parsed.pgPort) ? parsed.pgPort : defaults.pgPort,
      httpPort: isValidPort(parsed.httpPort) ? parsed.httpPort : defaults.httpPort,
      runAtLoad: typeof parsed.runAtLoad === "boolean" ? parsed.runAtLoad : defaults.runAtLoad,
      quitPolicy,
      cliSymlinksInstalled:
        typeof parsed.cliSymlinksInstalled === "boolean"
          ? parsed.cliSymlinksInstalled
          : defaults.cliSymlinksInstalled,
      lastBootAt: typeof parsed.lastBootAt === "string" ? parsed.lastBootAt : null,
      lastError,
    };
  } catch {
    return defaults;
  }
}

export function saveStandaloneState(stateFile: string, state: StandaloneEngineState): void {
  const dir = path.dirname(stateFile);
  fs.mkdirSync(dir, { recursive: true });
  const tmpFile = `${stateFile}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmpFile, JSON.stringify(state, null, 2) + "\n", { mode: 0o600 });
  fs.renameSync(tmpFile, stateFile);
  try {
    fs.chmodSync(stateFile, 0o600);
  } catch {
    // Ignore on filesystems that do not support chmod.
  }
}
