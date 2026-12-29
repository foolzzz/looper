import { EventEmitter } from "node:events";
import type { SpawnOptions } from "node:child_process";
import { describe, expect, it, vi } from "vitest";
import {
  DEFAULT_INSTALLED_COMPUTER_USE_APP,
  DesktopServiceManager,
  parseDesktopDoctorOutput,
  parseDesktopServiceStatusOutput,
  resolveBundledComputerUseApp,
  resolveSystemSettingsUrl,
} from "./desktop-service-manager";
import { registerDesktopDoctorIpc } from "../main/ipc-desktop-doctor";

describe("DesktopServiceManager", () => {
  it("parses running, busy, and stopped JSON status outputs", () => {
    const running = parseDesktopServiceStatusOutput(
      JSON.stringify({
        running: true,
        socket: "/tmp/desktop.sock",
        code: "ok",
        health: { accessibility_trusted: true, screen_recording_trusted: true },
      }),
      "",
      null,
    );
    expect(running).toEqual({
      running: true,
      socket: "/tmp/desktop.sock",
      code: "ok",
      holderSessionId: undefined,
      accessibilityTrusted: true,
      screenRecordingTrusted: true,
    });

    const stopped = parseDesktopServiceStatusOutput(
      JSON.stringify({
        running: false,
        socket: "/tmp/desktop.sock",
        code: "desktop_unavailable",
        holder_session_id: null,
      }),
      "",
      new Error("exit code 1"),
    );
    expect(stopped.running).toBe(false);
    expect(stopped.code).toBe("desktop_unavailable");
    expect(stopped.error).toBeUndefined();

    const fallback = parseDesktopServiceStatusOutput("", "binary not found", new Error("ENOENT"));
    expect(fallback.running).toBe(false);
    expect(fallback.error).toBe("binary not found");
  });

  it("spawns looper desktop-service serve detached with shell: false and polls until running", async () => {
    const execCalls: Array<{ file: string; args: readonly string[] }> = [];
    const spawnCalls: Array<{ file: string; args: readonly string[]; options: SpawnOptions }> = [];
    let statusChecks = 0;
    let unrefCalled = false;

    const fakeChild = Object.assign(new EventEmitter(), {
      pid: 4242,
      unref: () => {
        unrefCalled = true;
      },
      kill: () => true,
    });

    const manager = new DesktopServiceManager({
      env: { LOOPER_BIN: "/opt/looper/bin/looper" },
      existsFn: (p) => p === "/opt/looper/bin/looper",
      pollDelayMs: 0,
      startPollAttempts: 3,
      execFileFn: (file, args, _opts, cb) => {
        execCalls.push({ file, args });
        statusChecks += 1;
        // 1st call (pre-check): stopped; 2nd call (poll 1): running!
        const running = statusChecks >= 2;
        cb(
          running ? null : new Error("exit 1"),
          JSON.stringify({ running, socket: "/tmp/desktop.sock", code: running ? "ok" : "desktop_unavailable" }),
          "",
        );
      },
      spawnFn: (file, args, options) => {
        spawnCalls.push({ file, args, options });
        return fakeChild;
      },
    });

    const res = await manager.start();
    expect(res).toEqual({ ok: true, running: true });
    expect(unrefCalled).toBe(true);
    expect(spawnCalls).toHaveLength(1);
    expect(spawnCalls[0]!.file).toBe("/opt/looper/bin/looper");
    expect(spawnCalls[0]!.args).toEqual(["desktop-service", "serve"]);
    expect(spawnCalls[0]!.options.shell).toBe(false);
    expect(spawnCalls[0]!.options.detached).toBe(true);
    expect(spawnCalls[0]!.options.stdio).toBe("ignore");
    expect(execCalls.map((c) => c.args)).toEqual([
      ["desktop-service", "status", "--json"],
      ["desktop-service", "status", "--json"],
    ]);
  });

  it("does not spawn a second daemon when already running", async () => {
    let spawned = false;
    const manager = new DesktopServiceManager({
      env: { LOOPER_BIN: "/bin/looper" },
      existsFn: (p) => p === "/bin/looper",
      execFileFn: (_file, _args, _opts, cb) => {
        cb(null, JSON.stringify({ running: true, code: "ok" }), "");
      },
      spawnFn: () => {
        spawned = true;
        throw new Error("should not spawn");
      },
    });

    const res = await manager.start();
    expect(res).toEqual({ ok: true, running: true });
    expect(spawned).toBe(false);
  });

  it("stops daemon via execFile desktop-service stop --json and terminates tracked child", async () => {
    const execCalls: Array<readonly string[]> = [];
    let running = false;
    let killSignal: string | null = null;

    const fakeChild = Object.assign(new EventEmitter(), {
      pid: 9001,
      unref: () => {},
      kill: (sig?: NodeJS.Signals | number) => {
        killSignal = String(sig ?? "");
        running = false;
        return true;
      },
    });

    const manager = new DesktopServiceManager({
      env: { LOOPER_BIN: "/bin/looper" },
      existsFn: (p) => p === "/bin/looper",
      pollDelayMs: 0,
      execFileFn: (_file, args, _opts, cb) => {
        execCalls.push(args);
        if (args[1] === "stop") {
          cb(null, JSON.stringify({ daemon_signaled: true, lease_revoked: true, stop_code: "ok" }), "");
          return;
        }
        cb(running ? null : new Error("exit 1"), JSON.stringify({ running, code: running ? "ok" : "desktop_unavailable" }), "");
      },
      spawnFn: () => {
        running = true;
        return fakeChild;
      },
    });

    expect(await manager.start()).toEqual({ ok: true, running: true });
    const stopRes = await manager.stop();
    expect(stopRes).toEqual({ ok: true, running: false });
    expect(killSignal).toBe("SIGTERM");
    expect(execCalls).toContainEqual(["desktop-service", "stop", "--json"]);
  });

  it("runs doctor, installAgent, uninstallAgent, and restart via execFile", async () => {
    const execCalls: Array<readonly string[]> = [];
    const manager = new DesktopServiceManager({
      env: { LOOPER_BIN: "/bin/looper" },
      existsFn: (p) => p === "/bin/looper",
      execFileFn: (_file, args, _opts, cb) => {
        execCalls.push(args);
        if (args[1] === "doctor") {
          cb(
            null,
            JSON.stringify({
              ok: true,
              label: "com.looper.desktop",
              socket: "/tmp/desktop.sock",
              plist_path: "/Users/test/Library/LaunchAgents/com.looper.desktop.plist",
              checks: [
                { id: "launch_agent_plist", status: "ok", ok: true, detail: "installed" },
                { id: "socket_ipc", status: "ok", ok: true, detail: "reachable" },
              ],
              remediation: [],
            }),
            "",
          );
          return;
        }
        if (args[1] === "install-agent") {
          cb(null, JSON.stringify({ ok: true, installed: true, loaded: true, plist_path: "/tmp/a.plist" }), "");
          return;
        }
        if (args[1] === "restart") {
          cb(null, JSON.stringify({ ok: true, restarted: true, ready: true }), "");
          return;
        }
        if (args[1] === "uninstall-agent") {
          cb(null, JSON.stringify({ ok: true, plist_path: "/tmp/a.plist" }), "");
          return;
        }
        cb(new Error("unexpected"), "", "");
      },
    });

    const report = await manager.doctor();
    expect(report.ok).toBe(true);
    expect(report.label).toBe("com.looper.desktop");
    expect(report.checks).toHaveLength(2);

    const installed = await manager.installAgent();
    expect(installed).toMatchObject({ ok: true, installed: true, loaded: true, plistPath: "/tmp/a.plist" });

    const restarted = await manager.restart();
    expect(restarted).toMatchObject({ ok: true, restarted: true, ready: true });

    const uninstalled = await manager.uninstallAgent();
    expect(uninstalled.ok).toBe(true);

    expect(execCalls).toEqual([
      ["desktop", "doctor", "--json"],
      ["desktop", "install-agent", "--json"],
      ["desktop", "restart", "--json"],
      ["desktop", "uninstall-agent", "--json"],
    ]);

    const fallback = parseDesktopDoctorOutput("", "looper missing", new Error("ENOENT"));
    expect(fallback.ok).toBe(false);
    expect(fallback.error).toBe("looper missing");
  });

  it("parses extended doctor check metadata and enforces strict System Settings URL allowlist", () => {
    const parsed = parseDesktopDoctorOutput(
      JSON.stringify({
        ok: false,
        label: "com.looper.desktop",
        platform: "darwin",
        checks: [
          {
            id: "socket_ipc",
            status: "ok",
            ok: true,
            latency_ms: 4.5,
            detail: "Socket reachable (4.5 ms)",
          },
          {
            id: "machine_lease",
            status: "ok",
            ok: true,
            state: "held",
            holder_session_id: "ds-123",
            detail: "Held by ds-123",
          },
        ],
        remediation: [],
      }),
      "",
      null,
    );
    expect(parsed.platform).toBe("darwin");
    expect(parsed.checks[0]?.latencyMs).toBe(4.5);
    expect(parsed.checks[1]?.state).toBe("held");
    expect(parsed.checks[1]?.holderSessionId).toBe("ds-123");

    expect(resolveSystemSettingsUrl("accessibility")).toBe(
      "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    );
    expect(resolveSystemSettingsUrl("screen_recording")).toBe(
      "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    );
    expect(resolveSystemSettingsUrl("https://evil.example")).toBeNull();
    expect(resolveSystemSettingsUrl("javascript:alert(1)")).toBeNull();
    expect(resolveSystemSettingsUrl("")).toBeNull();
  });

  it("registers local-only doctor IPC handlers and blocks unsupported settings panes", async () => {
    const handlers = new Map<string, (...args: unknown[]) => Promise<unknown>>();
    let serverKind = "local";
    const openExternal = vi.fn(async () => {});
    const onServiceRunningChange = vi.fn();

    registerDesktopDoctorIpc({
      ipcMain: {
        handle: (channel: string, listener: (...args: unknown[]) => Promise<unknown>) => {
          handlers.set(channel, listener);
        },
      },
      getActiveServer: () => ({ kind: serverKind }),
      desktopServiceManager: {
        doctor: vi.fn(async () => ({
          ok: true,
          checks: [{ id: "socket_ipc", status: "ok", ok: true, detail: "ok" }],
          remediation: [],
        })),
        installAgent: vi.fn(async () => ({ ok: true, installed: true, loaded: true })),
        restart: vi.fn(async () => ({ ok: true, restarted: true, ready: true })),
        requestPermissions: vi.fn(async () => ({
          ok: true,
          prompted: true,
          method: "rpc",
          accessibilityTrusted: false,
          screenRecordingTrusted: false,
          bundleId: "com.looper.desktop",
        })),
      },
      openExternal,
      onServiceRunningChange,
    });

    const doctorHandler = handlers.get("looper-desktop:desktop-service-doctor")!;
    const reqPermHandler = handlers.get("looper-desktop:desktop-service-request-permissions")!;
    const settingsHandler = handlers.get("looper-desktop:desktop-service-open-system-settings")!;

    const docRes = (await doctorHandler({})) as { ok: boolean };
    expect(docRes.ok).toBe(true);
    expect(onServiceRunningChange).toHaveBeenCalledWith(true);

    const permRes = (await reqPermHandler({})) as { ok: boolean; prompted?: boolean };
    expect(permRes.ok).toBe(true);
    expect(permRes.prompted).toBe(true);

    const openOk = (await settingsHandler({}, "accessibility")) as { ok: boolean };
    expect(openOk).toEqual({ ok: true });
    expect(openExternal).toHaveBeenCalledWith(
      "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    );

    const openBad = (await settingsHandler({}, "arbitrary://url")) as { ok: boolean; error?: string };
    expect(openBad).toEqual({ ok: false, error: "unsupported_settings_pane" });
    expect(openExternal).toHaveBeenCalledTimes(1);

    // Remote server views must be rejected.
    serverKind = "remote";
    const remoteRes = (await settingsHandler({}, "accessibility")) as { ok: boolean; error?: string };
    expect(remoteRes.ok).toBe(false);
    expect(remoteRes.error).toContain("Local Looper server");

    const remotePermRes = (await reqPermHandler({})) as { ok: boolean; error?: string };
    expect(remotePermRes.ok).toBe(false);
    expect(remotePermRes.error).toContain("Local Looper server");
  });

  it("resolves bundled Looper Computer Use.app from resourcesPath and passes LOOPER_COMPUTER_USE_APP", async () => {
    const packagedExe = "/Custom/Looper.app/Contents/Resources/Looper Computer Use.app/Contents/MacOS/Looper Computer Use";
    const installedExe = `${DEFAULT_INSTALLED_COMPUTER_USE_APP}/Contents/MacOS/Looper Computer Use`;

    expect(
      resolveBundledComputerUseApp("/Custom/Looper.app/Contents/Resources", (p) => p === packagedExe),
    ).toBe("/Custom/Looper.app/Contents/Resources/Looper Computer Use.app");

    expect(
      resolveBundledComputerUseApp("/Nonexistent", (p) => p === installedExe),
    ).toBe(DEFAULT_INSTALLED_COMPUTER_USE_APP);

    expect(resolveBundledComputerUseApp("/Nonexistent", () => false)).toBeNull();

    let capturedEnv: NodeJS.ProcessEnv | undefined;
    const manager = new DesktopServiceManager({
      env: {},
      resourcesPath: "/Custom/Looper.app/Contents/Resources",
      existsFn: (p) => p === packagedExe,
      execFileFn: (_file, args, opts, cb) => {
        capturedEnv = opts.env;
        if (args[1] === "request-permissions") {
          cb(
            null,
            JSON.stringify({
              ok: true,
              prompted: true,
              method: "rpc",
              accessibility_trusted: true,
              screen_recording_trusted: false,
              bundle_id: "com.looper.desktop",
            }),
            "",
          );
          return;
        }
        cb(null, JSON.stringify({ ok: true }), "");
      },
    });

    const perm = await manager.requestPermissions();
    expect(perm.ok).toBe(true);
    expect(perm.prompted).toBe(true);
    expect(perm.accessibilityTrusted).toBe(true);
    expect(perm.screenRecordingTrusted).toBe(false);
    expect(capturedEnv?.LOOPER_COMPUTER_USE_APP).toBe(
      "/Custom/Looper.app/Contents/Resources/Looper Computer Use.app",
    );
  });
});
