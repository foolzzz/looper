// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ShortcutSettingsSection } from "@/components/shortcut-settings";
import { applyLocale } from "@/lib/i18n";
import { SETTINGS_PAGES, isSettingsPage } from "@/lib/settings-pages";
import { SHORTCUTS_STORAGE_KEY } from "@/lib/shortcuts-registry";
import { SettingsPage } from "@/pages/settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("ShortcutSettingsSection", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  });

  it("registers shortcuts in SETTINGS_PAGES and renders in SettingsPage without network fetches", () => {
    expect(isSettingsPage("shortcuts")).toBe(true);
    expect(SETTINGS_PAGES.some((page) => page.id === "shortcuts" && page.label === "Shortcuts")).toBe(true);

    const fetchSpy = vi.spyOn(globalThis, "fetch");
    act(() => root.render(<SettingsPage sub="shortcuts" />));
    expect(container.textContent).toContain("Workbench Keyboard Shortcuts");
    expect(container.textContent).toContain("Command Palette");
    expect(container.textContent).toContain("Terminal Drawer");
    expect(container.textContent).toContain("Split Pane");
    expect(container.textContent).toContain("Save File");
    expect(container.textContent).toContain("Pop Out Window");
    expect(container.textContent).toContain("Quick Ask");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("records a custom shortcut, flags conflicts, and resets to defaults", () => {
    act(() => root.render(<ShortcutSettingsSection />));

    // Record a binding for Terminal Drawer that collides with Command Palette (Mod+K).
    const recordBtn = container.querySelector(
      'button[aria-label="Record shortcut for Terminal Drawer"]',
    ) as HTMLButtonElement;
    expect(recordBtn).not.toBeNull();
    act(() => recordBtn.click());
    expect(recordBtn.textContent).toContain("Press keys");

    act(() => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "k",
          code: "KeyK",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });

    // Conflict alert banner and per-row badge appear, and override persists in localStorage.
    expect(container.textContent).toContain("Shortcut conflict detected (1)");
    expect(container.textContent).toContain("Conflicts with Command Palette");
    expect(JSON.parse(window.localStorage.getItem(SHORTCUTS_STORAGE_KEY) || "{}")).toEqual({
      terminal_drawer: "Mod+K",
    });

    // Reset all restores defaults and clears conflicts + localStorage.
    const resetAllBtn = [...container.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Reset all to defaults"),
    ) as HTMLButtonElement;
    expect(resetAllBtn.disabled).toBe(false);
    act(() => resetAllBtn.click());

    expect(container.textContent).not.toContain("Shortcut conflict detected");
    expect(window.localStorage.getItem(SHORTCUTS_STORAGE_KEY)).toBeNull();
    expect(resetAllBtn.disabled).toBe(true);
  });

  it("switches shortcut labels, controls, and conflict warnings between zh and en live", () => {
    act(() => root.render(<ShortcutSettingsSection />));
    expect(container.textContent).toContain("Workbench Keyboard Shortcuts");

    act(() => {
      applyLocale("zh");
    });
    expect(container.textContent).toContain("工作台键盘快捷键");
    expect(container.textContent).toContain("命令面板");
    expect(container.textContent).toContain("终端抽屉");
    expect(container.textContent).toContain("分屏预览");
    expect(container.textContent).toContain("保存文件");
    expect(container.textContent).toContain("弹出独立窗口");
    expect(container.textContent).toContain("快速提问");
    expect(container.textContent).toContain("全部恢复默认");

    const recordBtn = container.querySelector(
      'button[aria-label="录制 终端抽屉 的快捷键"]',
    ) as HTMLButtonElement;
    expect(recordBtn).not.toBeNull();
    act(() => recordBtn.click());
    expect(recordBtn.textContent).toContain("请按键");

    act(() => {
      window.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "k",
          code: "KeyK",
          ctrlKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    expect(container.textContent).toContain("检测到快捷键冲突（1）");
    expect(container.textContent).toContain("与 命令面板 冲突");

    act(() => {
      applyLocale("en");
    });
    expect(container.textContent).toContain("Shortcut conflict detected (1)");
    expect(container.textContent).toContain("Conflicts with Command Palette");
  });
});
