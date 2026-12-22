import { execFile as nodeExecFile } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export type WorktreeAppId =
  | "cursor"
  | "vscode"
  | "zed"
  | "xcode"
  | "ghostty"
  | "iterm"
  | "terminal"
  | "finder";

export interface WorktreeApp {
  id: WorktreeAppId;
  label: string;
  bundlePath?: string;
}

interface AppDefinition {
  id: WorktreeAppId;
  label: string;
  macBundles: string[];
}

const APP_DEFINITIONS: AppDefinition[] = [
  {
    id: "cursor",
    label: "Cursor",
    macBundles: ["/Applications/Cursor.app", path.join(os.homedir(), "Applications", "Cursor.app")],
  },
  {
    id: "vscode",
    label: "VS Code",
    macBundles: [
      "/Applications/Visual Studio Code.app",
      path.join(os.homedir(), "Applications", "Visual Studio Code.app"),
    ],
  },
  {
    id: "zed",
    label: "Zed",
    macBundles: ["/Applications/Zed.app", path.join(os.homedir(), "Applications", "Zed.app")],
  },
  {
    id: "xcode",
    label: "Xcode",
    macBundles: ["/Applications/Xcode.app"],
  },
  {
    id: "ghostty",
    label: "Ghostty",
    macBundles: ["/Applications/Ghostty.app", path.join(os.homedir(), "Applications", "Ghostty.app")],
  },
  {
    id: "iterm",
    label: "iTerm",
    macBundles: ["/Applications/iTerm.app", path.join(os.homedir(), "Applications", "iTerm.app")],
  },
  {
    id: "terminal",
    label: "Terminal",
    macBundles: ["/System/Applications/Utilities/Terminal.app"],
  },
];

const ALLOWED_APP_IDS = new Set<WorktreeAppId>([
  "cursor",
  "vscode",
  "zed",
  "xcode",
  "ghostty",
  "iterm",
  "terminal",
  "finder",
]);

export const IDE_APP_PRIORITY: readonly WorktreeAppId[] = [
  "cursor",
  "vscode",
  "zed",
  "xcode",
  "finder",
];

export const TERMINAL_APP_PRIORITY: readonly WorktreeAppId[] = [
  "ghostty",
  "iterm",
  "terminal",
];

export function isWorktreeAppId(value: unknown): value is WorktreeAppId {
  return typeof value === "string" && ALLOWED_APP_IDS.has(value as WorktreeAppId);
}

export function pickPreferredIdeApp(
  installedApps: readonly WorktreeApp[],
  preferredId?: WorktreeAppId | null,
): WorktreeApp | null {
  if (preferredId && isWorktreeAppId(preferredId)) {
    const preferred = installedApps.find((app) => app.id === preferredId);
    if (preferred) return preferred;
  }
  for (const id of IDE_APP_PRIORITY) {
    const found = installedApps.find((app) => app.id === id);
    if (found) return found;
  }
  return installedApps[0] ?? null;
}

export function pickPreferredTerminalApp(
  installedApps: readonly WorktreeApp[],
  preferredId?: WorktreeAppId | null,
): WorktreeApp | null {
  if (preferredId && TERMINAL_APP_PRIORITY.includes(preferredId)) {
    const preferred = installedApps.find((app) => app.id === preferredId);
    if (preferred) return preferred;
  }
  for (const id of TERMINAL_APP_PRIORITY) {
    const found = installedApps.find((app) => app.id === id);
    if (found) return found;
  }
  return null;
}

/**
 * Strictly validate that `dirPath` is an existing local absolute directory.
 * Rejects empty strings, NUL bytes, URI schemes, relative paths, and non-directories.
 */
export function validateLocalDirectoryPath(dirPath: string): string {
  if (typeof dirPath !== "string" || !dirPath.trim()) {
    throw new Error("Directory path is required");
  }
  if (dirPath.includes("\0")) {
    throw new Error("Directory path contains invalid NUL byte");
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(dirPath.trim())) {
    throw new Error("URL schemes are not allowed as local directory paths");
  }
  if (!path.isAbsolute(dirPath)) {
    throw new Error("Directory path must be absolute");
  }
  const normalized = path.resolve(dirPath);
  const stat = fs.statSync(normalized);
  if (!stat.isDirectory()) {
    throw new Error(`Path is not a directory: ${normalized}`);
  }
  return normalized;
}

export function detectInstalledApps(
  platform: NodeJS.Platform = process.platform,
  existsFn: (p: string) => boolean = fs.existsSync,
): WorktreeApp[] {
  const found: WorktreeApp[] = [];
  if (platform === "darwin") {
    for (const def of APP_DEFINITIONS) {
      const matched = def.macBundles.find((bundle) => existsFn(bundle));
      if (matched) {
        found.push({ id: def.id, label: def.label, bundlePath: matched });
      }
    }
    found.push({ id: "finder", label: "Finder" });
  }
  return found;
}

export type ExecFileLike = (
  file: string,
  args: readonly string[],
  callback: (error: Error | null) => void,
) => void;

export async function openWorktreeInApp(
  dirPath: string,
  appId: WorktreeAppId = "finder",
  options?: {
    platform?: NodeJS.Platform;
    existsFn?: (p: string) => boolean;
    execFileFn?: ExecFileLike;
  },
): Promise<void> {
  if (!ALLOWED_APP_IDS.has(appId)) {
    throw new Error(`Unsupported app id: ${String(appId)}`);
  }
  const validatedDir = validateLocalDirectoryPath(dirPath);
  const platform = options?.platform ?? process.platform;
  const existsFn = options?.existsFn ?? fs.existsSync;
  const execFileFn: ExecFileLike =
    options?.execFileFn ??
    ((file, args, cb) => {
      nodeExecFile(file, args, (err) => cb(err));
    });

  if (platform !== "darwin") {
    throw new Error(`Worktree opener is currently implemented for macOS (got ${platform})`);
  }

  let args: string[];
  if (appId === "finder") {
    args = [validatedDir];
  } else {
    const installed = detectInstalledApps(platform, existsFn);
    const app = installed.find((entry) => entry.id === appId);
    if (!app?.bundlePath) {
      throw new Error(`Application '${appId}' is not installed`);
    }
    args = ["-a", app.bundlePath, validatedDir];
  }

  await new Promise<void>((resolve, reject) => {
    execFileFn("/usr/bin/open", args, (err) => {
      if (err) reject(err);
      else resolve();
    });
  });
}
