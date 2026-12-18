import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  MAX_PERSISTED_OPEN_POPOUTS,
  MIN_POPOUT_HEIGHT,
  MIN_POPOUT_WIDTH,
  PopoutOpenWindowsStore,
} from "./popout-bounds";
import type { DisplayWorkArea } from "./window-state";

const tempDirs: string[] = [];

function makeTempStorePath(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-popout-open-"));
  tempDirs.push(dir);
  return path.join(dir, "popout-windows.json");
}

afterEach(() => {
  while (tempDirs.length > 0) {
    fs.rmSync(tempDirs.pop()!, { recursive: true, force: true });
  }
});

describe("PopoutOpenWindowsStore", () => {
  const laptopDisplay: DisplayWorkArea = { x: 0, y: 25, width: 1512, height: 957 };
  const externalDisplay: DisplayWorkArea = { x: 1512, y: 0, width: 2560, height: 1415 };

  it("atomically saves and restores open popout windows with display clamping across relaunches", () => {
    const filePath = makeTempStorePath();
    const store = new PopoutOpenWindowsStore(filePath);

    store.save(
      [
        {
          key: "task:t-42",
          routeHash: "#work/task/t-42",
          title: "Task 42",
          bounds: { x: 2000, y: 120, width: 1100, height: 800 },
        },
        {
          key: "gates",
          routeHash: "work/view/gates",
          bounds: { x: 80, y: 60, width: 200, height: 150 },
        },
      ],
      "local",
    );

    const stat = fs.statSync(filePath);
    expect(stat.mode & 0o077).toBe(0);

    // Dual-monitor relaunch preserves coordinates on external monitor.
    const dualRestore = new PopoutOpenWindowsStore(filePath).load(
      [laptopDisplay, externalDisplay],
      "local",
    );
    expect(dualRestore).toEqual([
      {
        key: "task:t-42",
        routeHash: "#work/task/t-42",
        title: "Task 42",
        bounds: { x: 2000, y: 120, width: 1100, height: 800 },
      },
      {
        key: "gates",
        routeHash: "#work/view/gates",
        bounds: { x: 80, y: 60, width: MIN_POPOUT_WIDTH, height: MIN_POPOUT_HEIGHT },
      },
    ]);

    // External monitor disconnected -> clamped back into laptop work area.
    const laptopOnly = new PopoutOpenWindowsStore(filePath).load([laptopDisplay], "local");
    expect(laptopOnly[0].bounds.x).toBeGreaterThanOrEqual(laptopDisplay.x);
    expect(laptopOnly[0].bounds.x! + laptopOnly[0].bounds.width).toBeLessThanOrEqual(
      laptopDisplay.x + laptopDisplay.width,
    );
    expect(laptopOnly[0].bounds.y).toBeGreaterThanOrEqual(laptopDisplay.y);
    expect(laptopOnly[0].bounds.y! + laptopOnly[0].bounds.height).toBeLessThanOrEqual(
      laptopDisplay.y + laptopDisplay.height,
    );

    // Mismatched serverId does not restore popouts belonging to another server.
    expect(new PopoutOpenWindowsStore(filePath).load([laptopDisplay], "remote-1")).toEqual([]);
  });

  it("deduplicates keys, enforces max cap, and recovers from corrupt JSON", () => {
    const filePath = makeTempStorePath();
    const store = new PopoutOpenWindowsStore(filePath);

    const many = Array.from({ length: MAX_PERSISTED_OPEN_POPOUTS + 5 }, (_, idx) => ({
      key: idx === 1 ? "task:0" : `task:${idx}`,
      routeHash: `#work/task/${idx}`,
      bounds: { x: 100, y: 100, width: 900, height: 700 },
    }));
    const saved = store.save(many, "local");
    expect(saved).toHaveLength(MAX_PERSISTED_OPEN_POPOUTS);
    expect(new Set(saved.map((w) => w.key)).size).toBe(MAX_PERSISTED_OPEN_POPOUTS);

    fs.writeFileSync(filePath, "{corrupt", "utf8");
    expect(store.load([laptopDisplay], "local")).toEqual([]);

    store.clear();
    expect(fs.existsSync(filePath)).toBe(false);
  });
});
