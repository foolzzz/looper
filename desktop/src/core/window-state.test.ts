import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_WINDOW_HEIGHT,
  DEFAULT_WINDOW_WIDTH,
  MIN_WINDOW_HEIGHT,
  MIN_WINDOW_WIDTH,
  type DisplayWorkArea,
  clampWindowBounds,
  loadWindowState,
  saveWindowState,
} from "./window-state";

const tempDirs: string[] = [];

function makeTempStatePath(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-window-state-"));
  tempDirs.push(dir);
  return path.join(dir, "window-state.json");
}

afterEach(() => {
  while (tempDirs.length > 0) {
    fs.rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe("window-state", () => {
  const laptopDisplay: DisplayWorkArea = { x: 0, y: 25, width: 1512, height: 957 };
  const externalDisplay: DisplayWorkArea = { x: 1512, y: 0, width: 2560, height: 1415 };

  it("returns clamped defaults when no saved state exists", () => {
    const filePath = makeTempStatePath();
    const state = loadWindowState(filePath, [laptopDisplay]);
    expect(state).toEqual({
      width: DEFAULT_WINDOW_WIDTH,
      height: DEFAULT_WINDOW_HEIGHT,
      isMaximized: false,
    });
  });

  it("persists and reloads valid bounds with 0600 permissions", () => {
    const filePath = makeTempStatePath();
    saveWindowState(filePath, {
      x: 100,
      y: 80,
      width: 1280,
      height: 820,
      isMaximized: true,
    });

    const stat = fs.statSync(filePath);
    expect(stat.mode & 0o077).toBe(0);

    const restored = loadWindowState(filePath, [laptopDisplay, externalDisplay]);
    expect(restored).toEqual({
      x: 100,
      y: 80,
      width: 1280,
      height: 820,
      isMaximized: true,
    });
  });

  it("keeps bounds on secondary display when visible", () => {
    const clamped = clampWindowBounds(
      { x: 1800, y: 120, width: 1600, height: 1000, isMaximized: false },
      [laptopDisplay, externalDisplay],
    );
    expect(clamped).toEqual({
      x: 1800,
      y: 120,
      width: 1600,
      height: 1000,
      isMaximized: false,
    });
  });

  it("clamps bounds safely back onto visible display when external monitor disconnects", () => {
    // Window was saved on an external display to the right that is now disconnected.
    const clamped = clampWindowBounds(
      { x: 2400, y: 120, width: 1800, height: 1100, isMaximized: false },
      [laptopDisplay],
    );
    expect(clamped.width).toBe(laptopDisplay.width);
    expect(clamped.height).toBe(laptopDisplay.height);
    expect(clamped.x).toBe(laptopDisplay.x);
    expect(clamped.y).toBe(laptopDisplay.y);
  });

  it("clamps partially off-screen window completely inside work area", () => {
    const clamped = clampWindowBounds(
      { x: -300, y: -50, width: 1100, height: 700, isMaximized: false },
      [laptopDisplay],
    );
    expect(clamped).toEqual({
      x: 0,
      y: 25,
      width: 1100,
      height: 700,
      isMaximized: false,
    });
  });

  it("enforces minimum dimensions while respecting small work areas", () => {
    const normal = clampWindowBounds(
      { x: 40, y: 40, width: 200, height: 100, isMaximized: false },
      [laptopDisplay],
    );
    expect(normal.width).toBe(MIN_WINDOW_WIDTH);
    expect(normal.height).toBe(MIN_WINDOW_HEIGHT);

    const tinyDisplay: DisplayWorkArea = { x: 0, y: 0, width: 800, height: 600 };
    const tiny = clampWindowBounds(
      { x: 10, y: 10, width: 1200, height: 900, isMaximized: false },
      [tinyDisplay],
    );
    expect(tiny).toEqual({
      x: 0,
      y: 0,
      width: 800,
      height: 600,
      isMaximized: false,
    });
  });

  it("recovers gracefully from corrupt JSON on disk", () => {
    const filePath = makeTempStatePath();
    fs.writeFileSync(filePath, "{broken-json", "utf8");
    const state = loadWindowState(filePath, [laptopDisplay]);
    expect(state).toEqual({
      width: DEFAULT_WINDOW_WIDTH,
      height: DEFAULT_WINDOW_HEIGHT,
      isMaximized: false,
    });
  });
});
