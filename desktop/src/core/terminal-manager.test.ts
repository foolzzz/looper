import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { DesktopTerminalManager, validateTerminalCwd } from "./terminal-manager.js";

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

  it("opens a PTY session in a valid directory, executes a command, streams output and closes cleanly", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-term-"));
    let output = "";
    const manager = new DesktopTerminalManager({
      onData: (_id, chunk) => {
        output += chunk;
      },
      onExit: () => {},
    });
    managers.push(manager);

    try {
      const info = manager.open(tmpDir);
      expect(info.sessionId).toMatch(/^term-/);
      expect(manager.activeCount()).toBe(1);

      expect(manager.write(info.sessionId, "echo LOOPER_PTY_OK\n")).toBe(true);

      const deadline = Date.now() + 5000;
      while (!output.includes("LOOPER_PTY_OK") && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 50));
      }
      expect(output).toContain("LOOPER_PTY_OK");

      expect(manager.close(info.sessionId)).toBe(true);
      expect(manager.activeCount()).toBe(0);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
