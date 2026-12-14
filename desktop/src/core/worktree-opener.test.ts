import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  detectInstalledApps,
  openWorktreeInApp,
  validateLocalDirectoryPath,
} from "./worktree-opener";

const tempDirs: string[] = [];

function makeTempDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-desktop-wt-"));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    fs.rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe("worktree-opener", () => {
  it("validates existing absolute directories and rejects relative paths, NUL bytes, URLs, and files", () => {
    const dir = makeTempDir();
    const file = path.join(dir, "file.txt");
    fs.writeFileSync(file, "hi");

    expect(validateLocalDirectoryPath(dir)).toBe(path.resolve(dir));
    expect(() => validateLocalDirectoryPath("")).toThrow();
    expect(() => validateLocalDirectoryPath("relative/path")).toThrow();
    expect(() => validateLocalDirectoryPath(`${dir}\0/bad`)).toThrow();
    expect(() => validateLocalDirectoryPath("file:///tmp")).toThrow();
    expect(() => validateLocalDirectoryPath("https://example.com")).toThrow();
    expect(() => validateLocalDirectoryPath(file)).toThrow();
    expect(() => validateLocalDirectoryPath(path.join(dir, "does-not-exist"))).toThrow();
  });

  it("detects installed macOS apps and launches via execFile with exact argv", async () => {
    const dir = makeTempDir();
    const installedSet = new Set([
      "/Applications/Cursor.app",
      "/System/Applications/Utilities/Terminal.app",
    ]);
    const existsFn = (p: string) => installedSet.has(p);

    const apps = detectInstalledApps("darwin", existsFn);
    expect(apps.map((a) => a.id)).toEqual(["cursor", "terminal", "finder"]);

    const calls: Array<{ file: string; args: readonly string[] }> = [];
    await openWorktreeInApp(dir, "cursor", {
      platform: "darwin",
      existsFn,
      execFileFn: (file, args, cb) => {
        calls.push({ file, args });
        cb(null);
      },
    });
    expect(calls).toEqual([
      { file: "/usr/bin/open", args: ["-a", "/Applications/Cursor.app", path.resolve(dir)] },
    ]);

    await openWorktreeInApp(dir, "finder", {
      platform: "darwin",
      existsFn,
      execFileFn: (file, args, cb) => {
        calls.push({ file, args });
        cb(null);
      },
    });
    expect(calls[1]).toEqual({ file: "/usr/bin/open", args: [path.resolve(dir)] });

    await expect(
      openWorktreeInApp(dir, "zed", { platform: "darwin", existsFn }),
    ).rejects.toThrow(/not installed/);
  });
});
