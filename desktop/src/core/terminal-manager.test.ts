import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  buildSafeRemoteSshEnv,
  clampTerminalSize,
  DesktopTerminalManager,
  MAX_TERMINAL_COLS,
  MAX_TERMINAL_ROWS,
  MIN_TERMINAL_COLS,
  MIN_TERMINAL_ROWS,
  validateRemoteWorkdir,
  validateSshHost,
  validateTerminalCwd,
} from "./terminal-manager.js";

describe("DesktopTerminalManager", () => {
  const managers: DesktopTerminalManager[] = [];

  afterEach(() => {
    for (const m of managers) m.closeAll();
    managers.length = 0;
  });

  it("rejects relative and non-existent working directories", () => {
    expect(() => validateTerminalCwd("relative/dir")).toThrow(/absolute/i);
    expect(() => validateTerminalCwd("/definitely/missing/looper-term-dir-xyz")).toThrow();
  });

  it("clamps terminal resize dimensions to sane bounds", () => {
    expect(clampTerminalSize(120, 40)).toEqual({ cols: 120, rows: 40 });
    expect(clampTerminalSize(1, 0)).toEqual({ cols: MIN_TERMINAL_COLS, rows: MIN_TERMINAL_ROWS });
    expect(clampTerminalSize(9999, 9999)).toEqual({ cols: MAX_TERMINAL_COLS, rows: MAX_TERMINAL_ROWS });
    expect(clampTerminalSize(Number.NaN, Number.POSITIVE_INFINITY)).toEqual({ cols: 80, rows: 24 });
  });

  it("opens a PTY session in a valid directory, resizes, executes commands, streams output and closes cleanly", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-term-"));
    let output = "";
    const manager = new DesktopTerminalManager(
      {
        onData: (_id, chunk) => {
          output += chunk;
        },
        onExit: () => {},
      },
      { shell: "/bin/sh" },
    );
    managers.push(manager);

    try {
      expect(manager.resize("missing-session", 100, 30)).toBe(false);

      const info = manager.open(tmpDir);
      expect(info.sessionId).toMatch(/^term-/);
      expect(info.reused).toBe(false);
      expect(manager.activeCount()).toBe(1);

      expect(manager.resize(info.sessionId, 132, 42)).toBe(true);
      await new Promise((r) => setTimeout(r, 150));
      expect(manager.write(info.sessionId, "stty size && printf 'LOOPER_%s_OK\\n' PTY\n")).toBe(true);

      const deadline = Date.now() + 5000;
      while (!output.includes("LOOPER_PTY_OK") && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 50));
      }
      expect(output).toContain("LOOPER_PTY_OK");
      expect(output).toContain("42 132");
      expect(manager.getBuffer(info.sessionId)).toContain("LOOPER_PTY_OK");

      expect(manager.close(info.sessionId)).toBe(true);
      expect(manager.resize(info.sessionId, 80, 24)).toBe(false);
      expect(manager.activeCount()).toBe(0);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("reuses live PTY sessions by key with replay buffer and evicts LRU session at capacity", async () => {
    const dirA = fs.mkdtempSync(path.join(os.tmpdir(), "looper-term-a-"));
    const dirB = fs.mkdtempSync(path.join(os.tmpdir(), "looper-term-b-"));
    const dirC = fs.mkdtempSync(path.join(os.tmpdir(), "looper-term-c-"));
    const exited: string[] = [];
    const manager = new DesktopTerminalManager(
      {
        onData: () => {},
        onExit: (id) => {
          exited.push(id);
        },
      },
      { maxSessions: 2, shell: "/bin/sh" },
    );
    managers.push(manager);

    try {
      const sA = manager.open(dirA, { key: "task:A" });
      expect(sA.reused).toBe(false);
      expect(manager.write(sA.sessionId, "printf 'KEEP_ALIVE_A\\n'\n")).toBe(true);

      const deadline = Date.now() + 4000;
      while (!manager.getBuffer(sA.sessionId).includes("KEEP_ALIVE_A") && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 40));
      }

      const sB = manager.open(dirB, { key: "task:B" });
      expect(sB.reused).toBe(false);
      expect(manager.activeCount()).toBe(2);

      // Switching back to task:A reuses the exact same live PTY + buffered output with 0 shell restart
      // and promotes task:A to MRU so task:B becomes the LRU eviction candidate.
      const sAReused = manager.open(dirA, { key: "task:A" });
      expect(sAReused.sessionId).toBe(sA.sessionId);
      expect(sAReused.reused).toBe(true);
      expect(sAReused.buffer).toContain("KEEP_ALIVE_A");
      expect(manager.activeCount()).toBe(2);

      // Opening task:C at capacity 2 evicts LRU session (task:B), keeping task:A alive.
      const sC = manager.open(dirC, { key: "task:C" });
      expect(sC.reused).toBe(false);
      expect(manager.activeCount()).toBe(2);
      expect(exited).toContain(sB.sessionId);
      expect(manager.findByKey("task:A")?.sessionId).toBe(sA.sessionId);
      expect(manager.findByKey("task:B")).toBeNull();
      expect(manager.findByKey("task:C")?.sessionId).toBe(sC.sessionId);
    } finally {
      fs.rmSync(dirA, { recursive: true, force: true });
      fs.rmSync(dirB, { recursive: true, force: true });
      fs.rmSync(dirC, { recursive: true, force: true });
    }
  });

  it("validates SSH host allowlist, remote workdir, safe env stripping, and launches remote SSH PTY", async () => {
    expect(validateSshHost("dev@devbox.example.test", ["dev@devbox.example.test"])).toBe(
      "dev@devbox.example.test",
    );
    expect(() => validateSshHost("-oProxyCommand=evil")).toThrow(/Invalid SSH host/i);
    expect(() => validateSshHost("host with spaces")).toThrow(/Invalid SSH host/i);
    expect(() => validateSshHost("unregistered.host", ["dev@devbox.example.test"])).toThrow(
      /allowlist/i,
    );

    expect(validateRemoteWorkdir("/workspace/repo")).toBe("/workspace/repo");
    expect(validateRemoteWorkdir("~/repo")).toBe("~/repo");
    expect(() => validateRemoteWorkdir("relative/path")).toThrow(/absolute/i);
    expect(() => validateRemoteWorkdir("/tmp/bad\npath")).toThrow(/control/i);

    const safeEnv = buildSafeRemoteSshEnv({
      PATH: "/usr/bin:/bin",
      HOME: "/Users/test",
      SSH_AUTH_SOCK: "/tmp/ssh-agent.sock",
      LC_ALL: "en_US.UTF-8",
      OPENAI_API_KEY: "sk-secret",
      AWS_SECRET_ACCESS_KEY: "aws-secret",
      LOOPER_TOKEN: "tok-secret",
    });
    expect(safeEnv.PATH).toBe("/usr/bin:/bin");
    expect(safeEnv.SSH_AUTH_SOCK).toBe("/tmp/ssh-agent.sock");
    expect(safeEnv.LC_ALL).toBe("en_US.UTF-8");
    expect(safeEnv.OPENAI_API_KEY).toBeUndefined();
    expect(safeEnv.AWS_SECRET_ACCESS_KEY).toBeUndefined();
    expect(safeEnv.LOOPER_TOKEN).toBeUndefined();

    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-ssh-stub-"));
    const fakeSsh = path.join(tmpDir, "fake-ssh");
    fs.writeFileSync(
      fakeSsh,
      "#!/bin/sh\nprintf 'SSH_ARGS:%s\\n' \"$*\"\nexec /bin/sh\n",
      { mode: 0o755 },
    );

    let output = "";
    const manager = new DesktopTerminalManager({
      onData: (_id, chunk) => {
        output += chunk;
      },
      onExit: () => {},
    });
    managers.push(manager);

    try {
      const info = manager.openRemoteSsh({
        sshHost: "dev@devbox.example.test",
        remoteWorkdir: "/workspace/demo",
        key: "remote:task-1",
        allowedSshHosts: ["dev@devbox.example.test"],
        sshBin: fakeSsh,
      });
      expect(info.sessionId).toMatch(/^term-ssh-/);
      expect(info.remoteHost).toBe("dev@devbox.example.test");
      expect(info.reused).toBe(false);

      const deadline = Date.now() + 4000;
      while (!output.includes("SSH_ARGS:") && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 40));
      }
      expect(output).toContain("-tt -o BatchMode=yes -o ConnectTimeout=10 -- dev@devbox.example.test");
      expect(output).toContain("cd '/workspace/demo'");

      // Reusing by key returns existing session.
      const reused = manager.openRemoteSsh({
        sshHost: "dev@devbox.example.test",
        remoteWorkdir: "/workspace/demo",
        key: "remote:task-1",
        allowedSshHosts: ["dev@devbox.example.test"],
        sshBin: fakeSsh,
      });
      expect(reused.sessionId).toBe(info.sessionId);
      expect(reused.reused).toBe(true);

      expect(manager.close(info.sessionId)).toBe(true);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
