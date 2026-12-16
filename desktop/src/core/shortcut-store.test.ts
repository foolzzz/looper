import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_QUICK_ASK_ACCELERATOR,
  DEFAULT_SHORTCUT_CONFIG,
  SHORTCUT_PRESETS,
  ShortcutStore,
  formatAcceleratorForDisplay,
  formatAcceleratorReadable,
  loadShortcutConfig,
  normalizeAccelerator,
  saveShortcutConfig,
  validateAccelerator,
} from "./shortcut-store";

const tempDirs: string[] = [];

function createTempFile(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-shortcuts-"));
  tempDirs.push(dir);
  return path.join(dir, "shortcuts.json");
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("shortcut-store", () => {
  it("exports expected canonical presets including Option+Shift+Space normalized form", () => {
    const accelerators = SHORTCUT_PRESETS.map((p) => p.accelerator);
    expect(accelerators).toEqual([
      "Alt+Space",
      "CommandOrControl+Shift+L",
      "CommandOrControl+Shift+Space",
      "Alt+Shift+Space",
    ]);
    for (const preset of SHORTCUT_PRESETS) {
      const check = validateAccelerator(preset.accelerator);
      expect(check.valid).toBe(true);
      expect(check.normalized).toBe(preset.accelerator);
    }
  });

  it("normalizes aliases, modifier ordering, and valid key combinations", () => {
    expect(normalizeAccelerator("Alt+Space")).toBe("Alt+Space");
    expect(normalizeAccelerator("Option+Space")).toBe("Alt+Space");
    expect(normalizeAccelerator("Option+Shift+Space")).toBe("Alt+Shift+Space");
    expect(normalizeAccelerator("shift+option+space")).toBe("Alt+Shift+Space");
    expect(normalizeAccelerator("CmdOrCtrl+shift+l")).toBe("CommandOrControl+Shift+L");
    expect(normalizeAccelerator("ctrl+alt+k")).toBe("Control+Alt+K");
    expect(normalizeAccelerator("CommandOrControl++")).toBe("CommandOrControl+Plus");
    expect(normalizeAccelerator("CommandOrControl+ArrowUp")).toBe("CommandOrControl+Up");
    expect(normalizeAccelerator("Shift+F12")).toBe("Shift+F12");
  });

  it("rejects invalid, bare, shift-only, duplicate-modifier, and multi-key accelerators", () => {
    expect(validateAccelerator("").errorCode).toBe("empty");
    expect(validateAccelerator("   ").errorCode).toBe("empty");
    expect(validateAccelerator("Space").errorCode).toBe("missing_modifier");
    expect(validateAccelerator("A").errorCode).toBe("missing_modifier");
    expect(validateAccelerator("Shift+A").errorCode).toBe("shift_only_modifier");
    expect(validateAccelerator("Shift+Space").errorCode).toBe("shift_only_modifier");
    expect(validateAccelerator("Alt+Shift").errorCode).toBe("missing_key");
    expect(validateAccelerator("Alt+A+B").errorCode).toBe("multiple_keys");
    expect(validateAccelerator("Alt+Option+Space").errorCode).toBe("duplicate_modifier");
    expect(validateAccelerator("Alt+NotAKey").errorCode).toBe("invalid_token");
    expect(validateAccelerator("Alt++Space").errorCode).toBe("invalid_token");
  });

  it("formats accelerators for macOS, Windows, and Linux badges and readable tooltips", () => {
    expect(formatAcceleratorForDisplay("Alt+Space", "darwin")).toBe("⌥Space");
    expect(formatAcceleratorForDisplay("CommandOrControl+Shift+L", "darwin")).toBe("⌘⇧L");
    expect(formatAcceleratorForDisplay("CommandOrControl+Shift+Space", "darwin")).toBe("⌘⇧Space");
    expect(formatAcceleratorForDisplay("Option+Shift+Space", "darwin")).toBe("⌥⇧Space");
    expect(formatAcceleratorForDisplay("Control+Alt+Up", "darwin")).toBe("⌃⌥↑");

    expect(formatAcceleratorForDisplay("Alt+Space", "win32")).toBe("Alt+Space");
    expect(formatAcceleratorForDisplay("CommandOrControl+Shift+L", "win32")).toBe("Ctrl+Shift+L");
    expect(formatAcceleratorForDisplay("CommandOrControl+Shift+Space", "win32")).toBe("Ctrl+Shift+Space");
    expect(formatAcceleratorForDisplay("Option+Shift+Space", "linux")).toBe("Alt+Shift+Space");

    expect(formatAcceleratorReadable("Alt+Space", "darwin")).toBe("Option+Space");
    expect(formatAcceleratorReadable("CommandOrControl+Shift+L", "darwin")).toBe("Cmd+Shift+L");
    expect(formatAcceleratorReadable("Alt+Space", "win32")).toBe("Alt+Space");
    expect(formatAcceleratorReadable("CommandOrControl+Shift+L", "win32")).toBe("Ctrl+Shift+L");

    expect(formatAcceleratorForDisplay(null, "darwin")).toBe("");
    expect(formatAcceleratorReadable("", "win32")).toBe("");
  });

  it("loads defaults when missing or corrupt and persists atomically via ShortcutStore", () => {
    const filePath = createTempFile();
    expect(loadShortcutConfig(filePath)).toEqual(DEFAULT_SHORTCUT_CONFIG);

    const store = new ShortcutStore(filePath);
    expect(store.get()).toEqual({
      quickAskAccelerator: DEFAULT_QUICK_ASK_ACCELERATOR,
      enabled: true,
    });

    store.save({ quickAskAccelerator: "Option+Shift+Space", enabled: true });
    expect(loadShortcutConfig(filePath)).toEqual({
      quickAskAccelerator: "Alt+Shift+Space",
      enabled: true,
    });

    store.save({ quickAskAccelerator: "Alt+Shift+Space", enabled: false });
    expect(loadShortcutConfig(filePath)).toEqual({
      quickAskAccelerator: "Alt+Shift+Space",
      enabled: false,
    });

    store.save({ quickAskAccelerator: null, enabled: false });
    expect(loadShortcutConfig(filePath)).toEqual({
      quickAskAccelerator: null,
      enabled: false,
    });

    store.reset();
    expect(loadShortcutConfig(filePath)).toEqual(DEFAULT_SHORTCUT_CONFIG);

    // Corrupt JSON falls back safely to defaults
    fs.writeFileSync(filePath, "{not valid json", "utf8");
    expect(store.reload()).toEqual(DEFAULT_SHORTCUT_CONFIG);

    // Enabled with invalid accelerator falls back safely to default
    fs.writeFileSync(filePath, JSON.stringify({ quickAskAccelerator: "Space", enabled: true }), "utf8");
    expect(loadShortcutConfig(filePath)).toEqual(DEFAULT_SHORTCUT_CONFIG);

    // Disabled with invalid accelerator preserves disabled state with null accelerator
    fs.writeFileSync(filePath, JSON.stringify({ quickAskAccelerator: "Space", enabled: false }), "utf8");
    expect(loadShortcutConfig(filePath)).toEqual({ quickAskAccelerator: null, enabled: false });

    // Direct saveShortcutConfig normalizes
    const saved = saveShortcutConfig(filePath, {
      quickAskAccelerator: "cmdorctrl+shift+space",
      enabled: true,
    });
    expect(saved).toEqual({
      quickAskAccelerator: "CommandOrControl+Shift+Space",
      enabled: true,
    });
  });
});
