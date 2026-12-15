import { EventEmitter } from "node:events";
import type { SpawnOptions } from "node:child_process";
import { describe, expect, it } from "vitest";
import {
  DesktopServiceManager,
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
});
