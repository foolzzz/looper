import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  loadAppearanceConfig,
  localizeServerDisplayName,
  resolveDefaultDesktopLocale,
  saveAppearanceConfig,
} from "./appearance-store";

const tempDirs: string[] = [];

function createTempFile(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "looper-appearance-"));
  tempDirs.push(dir);
  return path.join(dir, "appearance.json");
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("appearance-store", () => {
  it("resolves default desktop locale from system locale", () => {
    expect(resolveDefaultDesktopLocale("zh-CN")).toBe("zh");
    expect(resolveDefaultDesktopLocale("zh-Hans-CN")).toBe("zh");
    expect(resolveDefaultDesktopLocale("ZH")).toBe("zh");
    expect(resolveDefaultDesktopLocale("en-US")).toBe("en");
    expect(resolveDefaultDesktopLocale("ja-JP")).toBe("en");
    expect(resolveDefaultDesktopLocale("")).toBe("en");
    expect(resolveDefaultDesktopLocale(undefined)).toBe("en");
  });

  it("localizes only the default Local Looper server name in zh", () => {
    expect(localizeServerDisplayName("Local Looper", "zh")).toBe("本地服务");
    expect(localizeServerDisplayName("Local Looper", "en")).toBe("Local Looper");
    expect(localizeServerDisplayName("Home Mac Studio", "zh")).toBe("Home Mac Studio");
    expect(localizeServerDisplayName("Home Mac Studio", "en")).toBe("Home Mac Studio");
  });

  it("loads defaults when missing or corrupt and persists both themePreference and locale", () => {
    const filePath = createTempFile();
    expect(loadAppearanceConfig(filePath)).toEqual({ themePreference: "light" });

    saveAppearanceConfig(filePath, { themePreference: "light", locale: "zh" });
    expect(loadAppearanceConfig(filePath)).toEqual({ themePreference: "light", locale: "zh" });

    saveAppearanceConfig(filePath, { themePreference: "system", locale: "en" });
    expect(loadAppearanceConfig(filePath)).toEqual({ themePreference: "system", locale: "en" });

    fs.writeFileSync(filePath, JSON.stringify({ themePreference: "invalid", locale: "fr" }), "utf8");
    expect(loadAppearanceConfig(filePath)).toEqual({ themePreference: "light" });

    saveAppearanceConfig(filePath, {
      themePreference: "dark",
      locale: "zh",
      preferredIdeApp: "cursor",
    });
    expect(loadAppearanceConfig(filePath)).toEqual({
      themePreference: "dark",
      locale: "zh",
      preferredIdeApp: "cursor",
    });

    fs.writeFileSync(
      filePath,
      JSON.stringify({ themePreference: "dark", preferredIdeApp: "not-a-valid-app" }),
      "utf8",
    );
    expect(loadAppearanceConfig(filePath)).toEqual({ themePreference: "dark" });
  });
});
