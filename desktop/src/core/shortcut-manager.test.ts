import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  GlobalShortcutManager,
  type GlobalShortcutAdapter,
  type ShortcutStateSnapshot,
  WORKBENCH_MENU_SHORTCUTS,
  WORKBENCH_PANE_IDS,
  getWorkbenchMenuShortcuts,
} from "./shortcut-manager";
import { DEFAULT_QUICK_ASK_ACCELERATOR, DEFAULT_WORKBENCH_ACCELERATOR, ShortcutStore } from "./shortcut-store";

const tempDirs: string[] = [];

function createTempStore(): ShortcutStore {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-shortcut-mgr-"));
  tempDirs.push(dir);
  return new ShortcutStore(path.join(dir, "shortcuts.json"));
}

interface MockGlobalShortcut {
  adapter: GlobalShortcutAdapter;
  active: Map<string, () => void>;
  calls: Array<{ op: "register" | "unregister"; accelerator: string }>;
  conflictSet: Set<string>;
  throwSet: Set<string>;
}

function createMockGlobalShortcut(options?: {
  conflicts?: string[];
  throws?: string[];
}): MockGlobalShortcut {
  const active = new Map<string, () => void>();
  const calls: Array<{ op: "register" | "unregister"; accelerator: string }> = [];
  const conflictSet = new Set(options?.conflicts ?? []);
  const throwSet = new Set(options?.throws ?? []);

  const adapter: GlobalShortcutAdapter = {
    register(accelerator: string, callback: () => void): boolean {
      calls.push({ op: "register", accelerator });
      if (throwSet.has(accelerator)) {
        throw new Error(`OS rejected ${accelerator}`);
      }
      if (conflictSet.has(accelerator) || active.has(accelerator)) {
        return false;
      }
      active.set(accelerator, callback);
      return true;
    },
    unregister(accelerator: string): void {
      calls.push({ op: "unregister", accelerator });
      active.delete(accelerator);
    },
    isRegistered(accelerator: string): boolean {
      return active.has(accelerator);
    },
  };

  return { adapter, active, calls, conflictSet, throwSet };
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("GlobalShortcutManager", () => {
  it("initializes default Quick Ask and workbench shortcuts and fires callbacks", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut();
    const onQuickAsk = vi.fn();
    const onToggleWorkbench = vi.fn();

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk,
      onToggleWorkbench,
      platform: "darwin",
    });

    const state = manager.initialize();
    expect(state.enabled).toBe(true);
    expect(state.quickAskAccelerator).toBe(DEFAULT_QUICK_ASK_ACCELERATOR);
    expect(state.registeredAccelerator).toBe(DEFAULT_QUICK_ASK_ACCELERATOR);
    expect(state.registered).toBe(true);
    expect(state.startupConflict).toBe(false);
    expect(state.displayLabel).toBe("⌥Space");
    expect(state.readableLabel).toBe("Option+Space");
    expect(state.workbenchAccelerator).toBe(DEFAULT_WORKBENCH_ACCELERATOR);

    mock.active.get("Alt+Space")?.();
    mock.active.get("CommandOrControl+Shift+L")?.();
    expect(onQuickAsk).toHaveBeenCalledTimes(1);
    expect(onToggleWorkbench).toHaveBeenCalledTimes(1);

    manager.dispose();
    expect(mock.active.size).toBe(0);
  });

  it("unregisters previous accelerator before registering next on live update", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut();
    const changes: ShortcutStateSnapshot[] = [];

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk: vi.fn(),
      onToggleWorkbench: vi.fn(),
      platform: "darwin",
      onChange: (s) => changes.push(s),
    });

    manager.initialize();
    mock.calls.length = 0;

    const result = manager.setQuickAskShortcut({
      accelerator: "Option+Shift+Space",
      enabled: true,
    });

    expect(result.ok).toBe(true);
    expect(mock.calls).toEqual([
      { op: "unregister", accelerator: "Alt+Space" },
      { op: "register", accelerator: "Alt+Shift+Space" },
    ]);
    expect(result.state.quickAskAccelerator).toBe("Alt+Shift+Space");
    expect(result.state.registeredAccelerator).toBe("Alt+Shift+Space");
    expect(result.state.displayLabel).toBe("⌥⇧Space");
    expect(store.get()).toEqual({ quickAskAccelerator: "Alt+Shift+Space", enabled: true });
    expect(changes).toHaveLength(1);
    expect(changes[0].displayLabel).toBe("⌥⇧Space");
  });

  it("detects OS conflict, rolls back cleanly to previous working shortcut, and preserves store", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut({
      conflicts: ["CommandOrControl+Shift+Space"],
    });
    const onQuickAsk = vi.fn();

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk,
      onToggleWorkbench: vi.fn(),
      platform: "darwin",
    });

    manager.initialize();
    mock.calls.length = 0;

    const result = manager.setQuickAskShortcut({
      accelerator: "CommandOrControl+Shift+Space",
      enabled: true,
    });

    expect(result.ok).toBe(false);
    expect(result.conflict).toBe(true);
    expect(result.rolledBack).toBe(true);
    expect(result.errorZh).toContain("⌘⇧Space");
    expect(result.errorZh).toContain("⌥Space");
    expect(result.errorEn).toContain("⌘⇧Space");
    expect(result.errorEn).toContain("⌥Space");
    expect(result.state.quickAskAccelerator).toBe("Alt+Space");
    expect(result.state.registeredAccelerator).toBe("Alt+Space");
    expect(result.state.registered).toBe(true);
    expect(store.get()).toEqual({ quickAskAccelerator: "Alt+Space", enabled: true });

    // Unregister previous -> attempt next -> rollback register previous
    expect(mock.calls).toEqual([
      { op: "unregister", accelerator: "Alt+Space" },
      { op: "register", accelerator: "CommandOrControl+Shift+Space" },
      { op: "register", accelerator: "Alt+Space" },
    ]);

    // Rolled-back shortcut still works
    mock.active.get("Alt+Space")?.();
    expect(onQuickAsk).toHaveBeenCalledTimes(1);
  });

  it("handles adapter throwing during register and still rolls back cleanly", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut({
      throws: ["CommandOrControl+Alt+K"],
    });

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk: vi.fn(),
      platform: "win32",
    });

    manager.initialize();
    const result = manager.setQuickAskShortcut({
      accelerator: "CommandOrControl+Alt+K",
      enabled: true,
    });

    expect(result.ok).toBe(false);
    expect(result.conflict).toBe(true);
    expect(result.rolledBack).toBe(true);
    expect(result.state.registeredAccelerator).toBe("Alt+Space");
    expect(result.state.displayLabel).toBe("Alt+Space");
  });

  it("handles startup conflict without crashing and clears startupConflict once user picks an available shortcut", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut({
      conflicts: ["Alt+Space"],
    });

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk: vi.fn(),
      onToggleWorkbench: vi.fn(),
      platform: "darwin",
    });

    const init = manager.initialize();
    expect(init.enabled).toBe(true);
    expect(init.registered).toBe(false);
    expect(init.registeredAccelerator).toBeNull();
    expect(init.startupConflict).toBe(true);

    const updated = manager.setQuickAskShortcut({
      accelerator: "CommandOrControl+Shift+Space",
      enabled: true,
    });
    expect(updated.ok).toBe(true);
    expect(updated.state.registered).toBe(true);
    expect(updated.state.startupConflict).toBe(false);
    expect(updated.state.registeredAccelerator).toBe("CommandOrControl+Shift+Space");
  });

  it("coordinates cleanly with workbench CommandOrControl+Shift+L preset on claim, conflict rollback, and release", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut();
    const onQuickAsk = vi.fn();
    const onToggleWorkbench = vi.fn();

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk,
      onToggleWorkbench,
      platform: "darwin",
    });

    manager.initialize();
    expect(mock.active.get("CommandOrControl+Shift+L")).toBe(onToggleWorkbench);

    // Claim CommandOrControl+Shift+L for Quick Ask
    const claimed = manager.setQuickAskShortcut({
      accelerator: "CommandOrControl+Shift+L",
      enabled: true,
    });
    expect(claimed.ok).toBe(true);
    expect(claimed.state.quickAskAccelerator).toBe("CommandOrControl+Shift+L");
    expect(claimed.state.displayLabel).toBe("⌘⇧L");
    expect(claimed.state.workbenchAccelerator).toBeNull();
    expect(mock.active.get("CommandOrControl+Shift+L")).toBe(onQuickAsk);
    expect(mock.active.has("Alt+Space")).toBe(false);

    // Move Quick Ask to Alt+Shift+Space -> workbench shortcut automatically restored
    const moved = manager.setQuickAskShortcut({
      accelerator: "Alt+Shift+Space",
      enabled: true,
    });
    expect(moved.ok).toBe(true);
    expect(moved.state.workbenchAccelerator).toBe("CommandOrControl+Shift+L");
    expect(mock.active.get("Alt+Shift+Space")).toBe(onQuickAsk);
    expect(mock.active.get("CommandOrControl+Shift+L")).toBe(onToggleWorkbench);

    // If OS rejects CommandOrControl+Shift+L when Quick Ask tries to claim it, both roll back
    mock.conflictSet.add("CommandOrControl+Shift+L");
    // Simulate conflict only for the Quick Ask register attempt (then free for workbench restore)
    let seenFail = false;
    const baseRegister = mock.adapter.register;
    mock.adapter.register = (acc, cb) => {
      if (acc === "CommandOrControl+Shift+L" && !seenFail) {
        seenFail = true;
        return false;
      }
      mock.conflictSet.delete("CommandOrControl+Shift+L");
      return baseRegister(acc, cb);
    };

    const failedClaim = manager.setQuickAskShortcut({
      accelerator: "CommandOrControl+Shift+L",
      enabled: true,
    });
    expect(failedClaim.ok).toBe(false);
    expect(failedClaim.conflict).toBe(true);
    expect(failedClaim.rolledBack).toBe(true);
    expect(mock.active.get("Alt+Shift+Space")).toBe(onQuickAsk);
    expect(mock.active.get("CommandOrControl+Shift+L")).toBe(onToggleWorkbench);
  });

  it("supports disabling, re-enabling remembered shortcut, invalid rejection, and reset", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut();

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk: vi.fn(),
      onToggleWorkbench: vi.fn(),
      platform: "darwin",
    });

    manager.initialize();
    manager.setQuickAskShortcut({ accelerator: "CommandOrControl+Shift+Space", enabled: true });

    // Invalid shortcut leaves active shortcut & store untouched
    const invalid = manager.setQuickAskShortcut({ accelerator: "Space", enabled: true });
    expect(invalid.ok).toBe(false);
    expect(invalid.invalid).toBe(true);
    expect(invalid.state.registeredAccelerator).toBe("CommandOrControl+Shift+Space");

    // Disable unregisters OS shortcut but remembers last accelerator
    const disabled = manager.setQuickAskShortcut({ enabled: false });
    expect(disabled.ok).toBe(true);
    expect(disabled.state.enabled).toBe(false);
    expect(disabled.state.registered).toBe(false);
    expect(disabled.state.registeredAccelerator).toBeNull();
    expect(disabled.state.displayLabel).toBe("");
    expect(disabled.state.quickAskAccelerator).toBe("CommandOrControl+Shift+Space");
    expect(mock.active.has("CommandOrControl+Shift+Space")).toBe(false);

    // Re-enable without specifying accelerator restores remembered shortcut
    const reenabled = manager.setQuickAskShortcut({ enabled: true });
    expect(reenabled.ok).toBe(true);
    expect(reenabled.state.enabled).toBe(true);
    expect(reenabled.state.registeredAccelerator).toBe("CommandOrControl+Shift+Space");
    expect(mock.active.has("CommandOrControl+Shift+Space")).toBe(true);

    // Reset restores Alt+Space
    const reset = manager.resetQuickAskShortcut();
    expect(reset.ok).toBe(true);
    expect(reset.state.quickAskAccelerator).toBe("Alt+Space");
    expect(reset.state.registeredAccelerator).toBe("Alt+Space");
    expect(mock.active.has("Alt+Space")).toBe(true);
    expect(mock.active.has("CommandOrControl+Shift+Space")).toBe(false);
  });

  it("skips OS adapter calls in headless mode while updating store and state", () => {
    const store = createTempStore();
    const mock = createMockGlobalShortcut();

    const manager = new GlobalShortcutManager({
      store,
      adapter: mock.adapter,
      onQuickAsk: vi.fn(),
      onToggleWorkbench: vi.fn(),
      skipOsRegistration: true,
      platform: "darwin",
    });

    const init = manager.initialize();
    expect(init.registered).toBe(true);
    expect(mock.calls).toHaveLength(0);

    const updated = manager.setQuickAskShortcut({ accelerator: "Alt+Shift+Space", enabled: true });
    expect(updated.ok).toBe(true);
    expect(updated.state.displayLabel).toBe("⌥⇧Space");
    expect(mock.calls).toHaveLength(0);
  });

  it("exposes Workbench menu shortcuts for Cmd+K, Cmd+Shift+B Task Board, Cmd+1..4 4-pane switching, and Toggle Live Diff", () => {
    expect(WORKBENCH_PANE_IDS).toEqual(["chat", "diff", "terminal", "browser"]);
    expect(WORKBENCH_MENU_SHORTCUTS.map((s) => s.accelerator)).toEqual([
      "CommandOrControl+K",
      "CommandOrControl+Shift+B",
      "CommandOrControl+1",
      "CommandOrControl+2",
      "CommandOrControl+3",
      "CommandOrControl+4",
      "CommandOrControl+Shift+D",
    ]);

    const macViews = getWorkbenchMenuShortcuts("darwin");
    expect(macViews.map((s) => [s.id, s.displayLabel])).toEqual([
      ["command_palette", "⌘K"],
      ["toggle_task_board", "⌘⇧B"],
      ["pane_chat", "⌘1"],
      ["pane_diff", "⌘2"],
      ["pane_terminal", "⌘3"],
      ["pane_browser", "⌘4"],
      ["toggle_diff", "⌘⇧D"],
    ]);

    const winViews = getWorkbenchMenuShortcuts("win32");
    expect(winViews[0].displayLabel).toBe("Ctrl+K");
    expect(winViews[1].displayLabel).toBe("Ctrl+Shift+B");
    expect(winViews[3].pane).toBe("diff");
  });
});
