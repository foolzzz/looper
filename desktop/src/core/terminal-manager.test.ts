import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  clampTerminalSize,
  DesktopTerminalManager,
  MAX_TERMINAL_COLS,
  MAX_TERMINAL_ROWS,
  MIN_TERMINAL_COLS,
  MIN_TERMINAL_ROWS,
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
    const manager = new DesktopTerminalManager({
      onData: (_id, chunk) => {
        output += chunk;
      },
      onExit: () => {},
    });
    managers.push(manager);

    try {
      expect(manager.resize("missing-session", 100, 30)).toBe(false);

      const info = manager.open(tmpDir);
      expect(info.sessionId).toMatch(/^term-/);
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

      expect(manager.close(info.sessionId)).toBe(true);
      expect(manager.resize(info.sessionId, 80, 24)).toBe(false);
      expect(manager.activeCount()).toBe(0);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
