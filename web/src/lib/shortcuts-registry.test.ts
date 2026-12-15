// @vitest-environment happy-dom
import { beforeEach, describe, expect, it } from "vitest";
import {
  DEFAULT_BINDINGS,
  DEFAULT_SHORTCUTS,
  SHORTCUTS_STORAGE_KEY,
  bindingFromKeyboardEvent,
  detectShortcutConflicts,
  formatBindingForDisplay,
  getEffectiveBindings,
  loadShortcutOverrides,
  matchesShortcutEvent,
  normalizeBinding,
  resetAllShortcutBindings,
  resetShortcutBinding,
  saveShortcutOverride,
} from "@/lib/shortcuts-registry";

describe("shortcuts-registry", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("exposes all six Workbench default shortcuts with zero default conflicts", () => {
    expect(DEFAULT_BINDINGS).toEqual({
      command_palette: "Mod+K",
      terminal_drawer: "Mod+J",
      split_pane: "Mod+\\",
      save_file: "Mod+S",
      pop_out_window: "Mod+Shift+N",
      quick_ask: "Option+Space",
    });
    expect(DEFAULT_SHORTCUTS).toHaveLength(6);
    expect(detectShortcutConflicts(DEFAULT_BINDINGS)).toEqual([]);
  });

  it("normalizes modifier order and key aliases canonically", () => {
    expect(normalizeBinding("shift+cmd+n")).toBe("Mod+Shift+N");
    expect(normalizeBinding("alt+space")).toBe("Option+Space");
    expect(normalizeBinding("mod+backslash")).toBe("Mod+\\");
    expect(normalizeBinding("  Mod + k ")).toBe("Mod+K");
    expect(normalizeBinding("Mod+Shift")).toBe("");
    expect(normalizeBinding("")).toBe("");
  });

  it("persists overrides in localStorage and supports per-key and full resets", () => {
    const updated = saveShortcutOverride("terminal_drawer", "shift+mod+t");
    expect(updated.terminal_drawer).toBe("Mod+Shift+T");
    expect(loadShortcutOverrides()).toEqual({ terminal_drawer: "Mod+Shift+T" });
    expect(JSON.parse(window.localStorage.getItem(SHORTCUTS_STORAGE_KEY) || "{}")).toEqual({
      terminal_drawer: "Mod+Shift+T",
    });

    // Saving the default binding removes the override entry.
    const backToDefault = saveShortcutOverride("terminal_drawer", "Mod+J");
    expect(backToDefault.terminal_drawer).toBe("Mod+J");
    expect(window.localStorage.getItem(SHORTCUTS_STORAGE_KEY)).toBeNull();

    // Multiple overrides + single reset + reset all.
    saveShortcutOverride("command_palette", "Mod+P");
    saveShortcutOverride("quick_ask", "Option+Q");
    expect(getEffectiveBindings().command_palette).toBe("Mod+P");
    expect(getEffectiveBindings().quick_ask).toBe("Option+Q");

    const afterSingle = resetShortcutBinding("command_palette");
    expect(afterSingle.command_palette).toBe("Mod+K");
    expect(afterSingle.quick_ask).toBe("Option+Q");

    const afterAll = resetAllShortcutBindings();
    expect(afterAll).toEqual(DEFAULT_BINDINGS);
    expect(window.localStorage.getItem(SHORTCUTS_STORAGE_KEY)).toBeNull();
  });

  it("ignores corrupt or unknown localStorage entries gracefully", () => {
    window.localStorage.setItem(SHORTCUTS_STORAGE_KEY, "{not valid json");
    expect(loadShortcutOverrides()).toEqual({});

    window.localStorage.setItem(
      SHORTCUTS_STORAGE_KEY,
      JSON.stringify({ unknown_id: "Mod+X", save_file: "Mod+Shift+S", split_pane: "" }),
    );
    expect(loadShortcutOverrides()).toEqual({ save_file: "Mod+Shift+S" });
  });

  it("detects conflicts even across unnormalized aliases", () => {
    const conflicts = detectShortcutConflicts({
      ...DEFAULT_BINDINGS,
      terminal_drawer: "cmd+k",
      quick_ask: "shift+mod+n",
    });
    expect(conflicts).toEqual([
      { binding: "Mod+K", ids: ["command_palette", "terminal_drawer"] },
      { binding: "Mod+Shift+N", ids: ["pop_out_window", "quick_ask"] },
    ]);
  });

  it("captures and matches keyboard events on both macOS and non-macOS", () => {
    const macPalette = {
      key: "k",
      code: "KeyK",
      metaKey: true,
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
    };
    expect(bindingFromKeyboardEvent(macPalette, true)).toBe("Mod+K");
    expect(matchesShortcutEvent(macPalette, "Mod+K", true)).toBe(true);
    expect(matchesShortcutEvent(macPalette, "Mod+J", true)).toBe(false);

    const winSplit = {
      key: "\\",
      code: "Backslash",
      metaKey: false,
      ctrlKey: true,
      altKey: false,
      shiftKey: false,
    };
    expect(bindingFromKeyboardEvent(winSplit, false)).toBe("Mod+\\");
    expect(matchesShortcutEvent(winSplit, "Mod+\\", false)).toBe(true);

    const bareModifier = {
      key: "Meta",
      code: "MetaLeft",
      metaKey: true,
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
    };
    expect(bindingFromKeyboardEvent(bareModifier, true)).toBeNull();

    expect(formatBindingForDisplay("Mod+Shift+N", true)).toBe("⌘⇧N");
    expect(formatBindingForDisplay("Mod+Shift+N", false)).toBe("Ctrl+Shift+N");
    expect(formatBindingForDisplay("Option+Space", true)).toBe("⌥Space");
    expect(formatBindingForDisplay("Option+Space", false)).toBe("Alt+Space");
  });
});
