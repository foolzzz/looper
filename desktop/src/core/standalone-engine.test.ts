import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  buildFallbackPath,
  buildServeEnvironment,
  captureLoginShellEnv,
  parseNullDelimitedEnv,
  resolveLoginShell,
} from "./shell-env";
import {
  StandaloneEngineManager,
  pickAvailableLoopbackPort,
  pruneOldRuntimeDirs,
  redactDiagnosticsText,
  renderOpsConfigToml,
} from "./standalone-engine";
import {
  canEnableKeeperForRuntimeRoot,
  isRunningFromReadOnlyVolume,
  locateBundledRuntimeDir,
  readRuntimeManifest,
  resolveStandalonePaths,
  resolveVersionedRuntimeDir,
} from "./standalone-paths";
import {
  checkAndCleanStalePostmasterPid,
  ensurePgPassword,
  renderLaunchdPlist,
  renderPgHbaConf,
  renderPostgresqlAutoConf,
} from "./standalone-pg";
import {
  DEFAULT_PG_PORT,
  DEFAULT_STANDALONE_HTTP_PORT,
  loadStandaloneState,
  saveStandaloneState,
} from "./standalone-state";

const tmpDirs: string[] = [];

function makeTempDir(prefix = "looper-standalone-test-"): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("standalone-paths", () => {
  it("keeps runtimes, pgdata, and ops.toml outside runtimeRoot and keeps runtimeRoot short for keeper sockets", () => {
    const fakeHome = "/Users/alice";
    const p = resolveStandalonePaths({ homeDir: fakeHome, env: { HOME: fakeHome } });
    expect(p.appSupportRoot).toBe("/Users/alice/Library/Application Support/Looper");
    expect(p.runtimeRoot).toBe("/Users/alice/.looper-app");
    expect(p.runtimesDir.startsWith(p.runtimeRoot)).toBe(false);
    expect(p.pgDataDir.startsWith(p.runtimeRoot)).toBe(false);
    expect(p.opsConfigFile.startsWith(p.runtimeRoot)).toBe(false);
    expect(canEnableKeeperForRuntimeRoot(p.runtimeRoot)).toBe(true);
    expect(
      canEnableKeeperForRuntimeRoot("/var/folders/xx/yyyyyyyyyyyy/T/very-long-temp-dir/Application Support/Looper/runtime-root"),
    ).toBe(false);
  });

  it("rejects path traversal in bundleId", () => {
    const p = resolveStandalonePaths({ homeDir: "/Users/alice", env: {} });
    expect(() => resolveVersionedRuntimeDir(p, "../escape")).toThrow(/Invalid bundleId/);
    expect(() => resolveVersionedRuntimeDir(p, "a/b")).toThrow(/Invalid bundleId/);
  });

  it("detects read-only DMG volumes and macOS App Translocation paths", () => {
    expect(isRunningFromReadOnlyVolume("/Volumes/Looper/Looper.app/Contents/MacOS/Looper")).toBe(true);
    expect(
      isRunningFromReadOnlyVolume("/private/var/folders/xx/yy/T/AppTranslocation/1234/d/Looper.app/Contents/MacOS/Looper"),
    ).toBe(true);
    expect(isRunningFromReadOnlyVolume("/Applications/Looper.app/Contents/MacOS/Looper")).toBe(false);
  });

  it("reads valid manifest.json and locates bundled runtime dir", () => {
    const dir = makeTempDir();
    const resDir = path.join(dir, "Resources");
    const bundleDir = path.join(resDir, "runtime-bundle");
    fs.mkdirSync(bundleDir, { recursive: true });
    fs.writeFileSync(
      path.join(bundleDir, "manifest.json"),
      JSON.stringify({
        schemaVersion: 1,
        bundleId: "2.15.91-pg17.12.0-deadbeef",
        looperVersion: "2.15.91",
        pythonVersion: "3.11.18",
        postgresVersion: "17.12.0",
        postgresMajor: 17,
        arch: "arm64",
        builtAt: "2026-12-18T00:00:00Z",
        contentSha256: "abc123",
      }),
    );

    expect(locateBundledRuntimeDir({ resourcesPath: resDir, env: {} })).toBe(bundleDir);
    const manifest = readRuntimeManifest(bundleDir);
    expect(manifest?.bundleId).toBe("2.15.91-pg17.12.0-deadbeef");
    expect(manifest?.postgresMajor).toBe(17);
  });
});

describe("shell-env", () => {
  it("filters login shell env to strict allowlist and parses NUL-delimited output", () => {
    const raw = [
      "PATH=/opt/homebrew/bin:/usr/bin:/bin",
      "LANG=zh_CN.UTF-8",
      "LC_ALL=zh_CN.UTF-8",
      "HTTPS_PROXY=http://127.0.0.1:7890",
      "SECRET_RANDOM_VAR=should-be-dropped",
      "AWS_SECRET_ACCESS_KEY=nope",
    ].join("\0");
    const parsed = parseNullDelimitedEnv(raw);
    expect(parsed.PATH).toBe("/opt/homebrew/bin:/usr/bin:/bin");
    expect(parsed.HTTPS_PROXY).toBe("http://127.0.0.1:7890");
    expect(parsed.SECRET_RANDOM_VAR).toBeUndefined();
    expect(parsed.AWS_SECRET_ACCESS_KEY).toBeUndefined();
  });

  it("falls back safely when login shell probe times out or fails", async () => {
    const res = await captureLoginShellEnv({
      env: { SHELL: "/bin/zsh", HOME: "/Users/alice" },
      homeDir: "/Users/alice",
      execFileFn: (_file, _args, _opts, cb) => {
        cb(new Error("Command timed out"), "", "");
      },
    });
    expect(res.fallbackUsed).toBe(true);
    expect(res.warning).toContain("fell back");
    expect(res.env.PATH).toBe(buildFallbackPath("/Users/alice"));
  });

  it("rejects untrusted SHELL paths and appends bundled bins after user PATH", () => {
    expect(resolveLoginShell({ SHELL: "/tmp/evil-shell" })).toBe("/bin/zsh");
    const serveEnv = buildServeEnvironment({
      capturedEnv: { PATH: "/opt/homebrew/bin:/usr/bin", HOME: "/Users/alice" },
      runtimeDir: "/Users/alice/Library/Application Support/Looper/runtimes/v1",
      homeDir: "/Users/alice",
    });
    const parts = serveEnv.PATH.split(":");
    expect(parts[0]).toBe("/opt/homebrew/bin");
    expect(parts.at(-2)).toBe("/Users/alice/Library/Application Support/Looper/runtimes/v1/python/bin");
    expect(parts.at(-1)).toBe("/Users/alice/Library/Application Support/Looper/runtimes/v1/postgres/bin");
  });
});

describe("standalone-state & standalone-pg", () => {
  it("persists and reloads state with 0600 permissions", () => {
    const dir = makeTempDir();
    const stateFile = path.join(dir, "engine-state.json");
    const initial = loadStandaloneState(stateFile);
    expect(initial.mode).toBe("unconfigured");
    expect(initial.pgPort).toBe(DEFAULT_PG_PORT);
    expect(initial.httpPort).toBe(DEFAULT_STANDALONE_HTTP_PORT);
    expect(initial.runAtLoad).toBe(true);

    saveStandaloneState(stateFile, {
      ...initial,
      mode: "standalone",
      activeBundleId: "2.15.91-pg17.12.0-12345678",
      httpPort: 18767,
      quitPolicy: "keep_running",
    });
    const stat = fs.statSync(stateFile);
    expect(stat.mode & 0o077).toBe(0);
    const reloaded = loadStandaloneState(stateFile);
    expect(reloaded.mode).toBe("standalone");
    expect(reloaded.httpPort).toBe(18767);
    expect(reloaded.quitPolicy).toBe("keep_running");
  });

  it("generates hardened pg_hba.conf, loopback-only postgresql.auto.conf, and escaped plist", () => {
    const dir = makeTempDir();
    const pwFile = path.join(dir, "pg-password");
    const pw1 = ensurePgPassword(pwFile);
    const pw2 = ensurePgPassword(pwFile);
    expect(pw1).toHaveLength(64);
    expect(pw1).toBe(pw2);
    expect(fs.statSync(pwFile).mode & 0o077).toBe(0);

    const hba = renderPgHbaConf();
    expect(hba).toContain("scram-sha-256");
    expect(hba).not.toContain("trust");
    expect(hba).not.toContain("0.0.0.0");

    const autoConf = renderPostgresqlAutoConf(54877);
    expect(autoConf).toContain("listen_addresses = '127.0.0.1'");
    expect(autoConf).toContain("unix_socket_directories = ''");
    expect(autoConf).toContain("port = 54877");

    const plist = renderLaunchdPlist({
      label: "com.looper.standalone.serve",
      programArguments: ["/Users/a & b/looper", "serve"],
      environmentVariables: { PATH: "/usr/bin:/bin" },
      stdoutPath: "/tmp/out.log",
      stderrPath: "/tmp/err.log",
      runAtLoad: true,
    });
    expect(plist).toContain("<string>/Users/a &amp; b/looper</string>");
    expect(plist).toContain("<true/>");
  });

  it("cleans stale postmaster.pid for dead or reused non-postgres PIDs and preserves live postgres PID", async () => {
    const dir = makeTempDir();
    const pidFile = path.join(dir, "postmaster.pid");

    // Case 1: dead PID
    fs.writeFileSync(pidFile, "999999\n/tmp/pgdata\n");
    const deadRes = await checkAndCleanStalePostmasterPid(dir, {
      isPidAliveFn: () => false,
    });
    expect(deadRes).toEqual({ hadPidFile: true, cleaned: true, livePostgresPid: null });
    expect(fs.existsSync(pidFile)).toBe(false);

    // Case 2: PID alive, but belongs to another process (PID reuse)
    fs.writeFileSync(pidFile, "4321\n/tmp/pgdata\n");
    const reuseRes = await checkAndCleanStalePostmasterPid(dir, {
      isPidAliveFn: () => true,
      execFileFn: (_f, _a, _o, cb) => cb(null, "/usr/bin/ssh-agent\n", ""),
    });
    expect(reuseRes).toEqual({ hadPidFile: true, cleaned: true, livePostgresPid: null });
    expect(fs.existsSync(pidFile)).toBe(false);

    // Case 3: live postgres PID
    fs.writeFileSync(pidFile, "4322\n/tmp/pgdata\n");
    const liveRes = await checkAndCleanStalePostmasterPid(dir, {
      isPidAliveFn: () => true,
      execFileFn: (_f, _a, _o, cb) => cb(null, "/path/to/postgres\n", ""),
    });
    expect(liveRes).toEqual({ hadPidFile: true, cleaned: false, livePostgresPid: 4322 });
    expect(fs.existsSync(pidFile)).toBe(true);
  });
});

describe("standalone-engine helpers", () => {
  it("redacts database passwords, bearer tokens, and looper tokens in diagnostics", () => {
    const raw = [
      'url = "postgresql://looper:supersecret123@127.0.0.1:54877/looper"',
      "Authorization: Bearer abc.def.ghi",
      "token=looper_dev_1234567890abcdef",
      "api_key = \"sk-ant-123456\"",
    ].join("\n");
    const clean = redactDiagnosticsText(raw);
    expect(clean).not.toContain("supersecret123");
    expect(clean).not.toContain("abc.def.ghi");
    expect(clean).not.toContain("looper_dev_1234567890abcdef");
    expect(clean).not.toContain("sk-ant-123456");
    expect(clean).toContain("postgresql://looper:[REDACTED]@127.0.0.1:54877/looper");
  });

  it("renders ops.toml with keeper=on and bundled pg_dump path", () => {
    const toml = renderOpsConfigToml({
      pgPort: 54877,
      pgPassword: "abc",
      httpPort: 18767,
      pgDumpPath: "/Users/alice/Library/Application Support/Looper/runtimes/v1/postgres/bin/pg_dump",
    });
    expect(toml).toContain('url = "postgresql://looper:abc@127.0.0.1:54877/looper"');
    expect(toml).toContain("port = 18767");
    expect(toml).toContain("[agent_host]");
    expect(toml).toContain('keeper = "on"');
    expect(toml).toContain("Application Support/Looper/runtimes/v1/postgres/bin/pg_dump");
  });

  it("prunes old runtime directories while preserving protected versions", () => {
    const dir = makeTempDir();
    const mk = (name: string, mtimeSec: number) => {
      const p = path.join(dir, name);
      fs.mkdirSync(p, { recursive: true });
      fs.utimesSync(p, mtimeSec, mtimeSec);
    };
    mk("v1", 1000);
    mk("v2", 2000);
    mk("v3", 3000);
    mk("v4", 4000);

    const removed = pruneOldRuntimeDirs(dir, new Set(["v4"]), 2);
    expect(removed.sort()).toEqual(["v1", "v2"]);
    expect(fs.existsSync(path.join(dir, "v3"))).toBe(true);
    expect(fs.existsSync(path.join(dir, "v4"))).toBe(true);
  });

  it("skips occupied ports and selects the first available loopback port", async () => {
    const picked = await pickAvailableLoopbackPort(54877, 54880, async (p) => p === 54879);
    expect(picked).toBe(54879);
  });

  it("refuses to clobber non-standalone CLI binaries without force=true", () => {
    const home = makeTempDir("looper-cli-home-");
    const appSupport = path.join(home, "Library", "Application Support", "Looper");
    const paths = resolveStandalonePaths({ homeDir: home, appSupportRoot: appSupport, env: { HOME: home } });

    const bundleDir = path.join(home, "bundle");
    fs.mkdirSync(path.join(bundleDir, "python", "bin"), { recursive: true });
    fs.writeFileSync(path.join(bundleDir, "python", "bin", "looper"), "#!/bin/sh\n");
    fs.writeFileSync(path.join(bundleDir, "python", "bin", "loopercli"), "#!/bin/sh\n");
    fs.writeFileSync(
      path.join(bundleDir, "manifest.json"),
      JSON.stringify({
        schemaVersion: 1,
        bundleId: "v1",
        looperVersion: "2.15.91",
        pythonVersion: "3.11.18",
        postgresVersion: "17.12.0",
        postgresMajor: 17,
        arch: "arm64",
        builtAt: "2026-12-18T00:00:00Z",
        contentSha256: "abc",
      }),
    );

    const runtimeV1 = path.join(paths.runtimesDir, "v1");
    fs.cpSync(bundleDir, runtimeV1, { recursive: true });
    fs.symlinkSync("v1", paths.currentRuntimeLink);

    const targetBin = path.join(home, ".local", "bin");
    fs.mkdirSync(targetBin, { recursive: true });
    fs.writeFileSync(path.join(targetBin, "looper"), "#!/bin/sh\necho external\n");

    const mgr = new StandaloneEngineManager({
      bundledRuntimeDir: bundleDir,
      paths,
      homeDir: home,
      useLaunchd: false,
      env: { HOME: home },
    });

    const first = mgr.installCliSymlinks({ targetBinDir: targetBin, force: false });
    expect(first.ok).toBe(false);
    expect(first.conflicts).toEqual([path.join(targetBin, "looper")]);

    const forced = mgr.installCliSymlinks({ targetBinDir: targetBin, force: true });
    expect(forced.ok).toBe(true);
    expect(fs.lstatSync(path.join(targetBin, "looper")).isSymbolicLink()).toBe(true);
  });
});
