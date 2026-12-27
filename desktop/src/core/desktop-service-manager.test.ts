import { EventEmitter } from "node:events";
import type { SpawnOptions } from "node:child_process";
import { describe, expect, it } from "vitest";
import {
  DesktopServiceManager,
  parseDesktopDoctorOutput,
  parseDesktopServiceStatusOutput,
} from "./desktop-service-manager";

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

  it("parses doctor JSON reports and handles malformed/error output", () => {
    const okReport = parseDesktopDoctorOutput(
      JSON.stringify({
        ok: true,
        platform: "darwin",
        label: "com.looper.desktop",
        socket: "/tmp/desktop.sock",
        checks: [
          { name: "launch_agent_plist", status: "ok", detail: "installed", remediation: null },
          { name: "accessibility_permission", status: "warn", detail: "missing", remediation: "Grant AX" },
        ],
      }),
      "",
      null,
    );
    expect(okReport.ok).toBe(true);
    expect(okReport.checks).toHaveLength(2);
    expect(okReport.checks[1]).toEqual({
      name: "accessibility_permission",
      status: "warn",
      detail: "missing",
      remediation: "Grant AX",
    });

    const errReport = parseDesktopDoctorOutput("", "command failed", new Error("ENOENT"));
    expect(errReport.ok).toBe(false);
    expect(errReport.checks).toEqual([]);
    expect(errReport.error).toBe("command failed");
  });

  it("invokes doctor, installAgent, uninstallAgent, and restart via looper desktop CLI", async () => {
    const execCalls: Array<readonly string[]> = [];
    const manager = new DesktopServiceManager({
      env: { LOOPER_BIN: "/opt/looper/bin/looper" },
      existsFn: (p) => p === "/opt/looper/bin/looper",
      execFileFn: (_file, args, _opts, cb) => {
        execCalls.push(args);
        if (args[0] === "desktop" && args[1] === "doctor") {
          cb(
            null,
            JSON.stringify({
              ok: true,
              label: "com.looper.desktop",
              checks: [{ name: "socket_reachable", status: "ok", detail: "ok", remediation: null }],
            }),
            "",
          );
          return;
        }
        if (args[0] === "desktop" && args[1] === "install-agent") {
          cb(null, JSON.stringify({ ok: true, installed: true, plist_path: "/tmp/com.looper.desktop.plist" }), "");
          return;
        }
        if (args[0] === "desktop" && args[1] === "uninstall-agent") {
          cb(null, JSON.stringify({ ok: true, uninstalled: true }), "");
          return;
        }
        if (args[0] === "desktop" && args[1] === "restart") {
          cb(null, JSON.stringify({ ok: true, restarted: true, socket_ready: true, ready_latency_ms: 145.5 }), "");
          return;
        }
        cb(null, JSON.stringify({ running: true, code: "ok" }), "");
      },
    });

    const doc = await manager.doctor();
    expect(doc.ok).toBe(true);
    expect(doc.checks[0]?.name).toBe("socket_reachable");

    const installed = await manager.installAgent();
    expect(installed).toEqual({
      ok: true,
      running: true,
      plistPath: "/tmp/com.looper.desktop.plist",
      error: undefined,
    });

    const restarted = await manager.restart();
    expect(restarted).toEqual({
      ok: true,
      running: true,
      readyLatencyMs: 145.5,
      error: undefined,
    });

    const uninstalled = await manager.uninstallAgent();
    expect(uninstalled.ok).toBe(true);

    expect(execCalls).toContainEqual(["desktop", "doctor", "--json"]);
    expect(execCalls).toContainEqual(["desktop", "install-agent", "--json"]);
    expect(execCalls).toContainEqual(["desktop", "restart", "--json"]);
    expect(execCalls).toContainEqual(["desktop", "uninstall-agent", "--json"]);
  });
});
