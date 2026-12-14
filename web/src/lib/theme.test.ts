// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  THEME_STORAGE_KEY,
  applyThemePreference,
  getStoredThemePreference,
  resolveTheme,
} from "@/lib/theme";

afterEach(() => {
  window.localStorage.removeItem(THEME_STORAGE_KEY);
  delete document.documentElement.dataset.theme;
  delete window.looperDesktop;
  vi.restoreAllMocks();
});

describe("theme preference", () => {
  it("defaults to dark and persists explicit light/dark choices to documentElement", () => {
    expect(getStoredThemePreference()).toBe("dark");
    expect(applyThemePreference("light")).toBe("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(getStoredThemePreference()).toBe("light");

    expect(applyThemePreference("dark")).toBe("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
  });

  it("resolves system theme via matchMedia and notifies Looper Desktop bridge", () => {
    const setTheme = vi.fn(async () => {});
    window.looperDesktop = {
      isDesktop: true,
      getContext: async () => ({
        isDesktop: true,
        isLocalServer: true,
        serverId: "local",
        serverName: "Local Looper",
      }),
      listApps: async () => [],
      openPath: async () => ({ ok: true }),
      setTheme,
    };

    vi.stubGlobal(
      "matchMedia",
      vi.fn(() => ({
        matches: true,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    );

    expect(resolveTheme("system")).toBe("light");
    expect(applyThemePreference("system")).toBe("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(setTheme).toHaveBeenCalledWith("system");
  });
});
