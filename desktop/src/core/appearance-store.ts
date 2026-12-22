import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { type WorktreeAppId, isWorktreeAppId } from "./worktree-opener";

export type ThemePreference = "dark" | "light" | "system";
export type DesktopLocale = "zh" | "en";

export interface AppearanceConfig {
  themePreference: ThemePreference;
  locale?: DesktopLocale;
  preferredIdeApp?: WorktreeAppId;
}

export function isThemePreference(value: unknown): value is ThemePreference {
  return value === "dark" || value === "light" || value === "system";
}

export function isDesktopLocale(value: unknown): value is DesktopLocale {
  return value === "zh" || value === "en";
}

export function resolveDefaultDesktopLocale(systemLocale?: string | null): DesktopLocale {
  if (typeof systemLocale === "string" && systemLocale.toLowerCase().startsWith("zh")) {
    return "zh";
  }
  return "en";
}

export function localizeServerDisplayName(name: string, locale: DesktopLocale): string {
  if (locale === "zh" && name === "Local Looper") {
    return "本地服务";
  }
  return name;
}

export function loadAppearanceConfig(filePath: string): AppearanceConfig {
  try {
    const raw = JSON.parse(fs.readFileSync(filePath, "utf8")) as {
      themePreference?: unknown;
      locale?: unknown;
      preferredIdeApp?: unknown;
    };
    const themePreference = isThemePreference(raw?.themePreference)
      ? raw.themePreference
      : "light";
    const locale = isDesktopLocale(raw?.locale) ? raw.locale : undefined;
    const preferredIdeApp = isWorktreeAppId(raw?.preferredIdeApp)
      ? raw.preferredIdeApp
      : undefined;
    return {
      themePreference,
      ...(locale ? { locale } : {}),
      ...(preferredIdeApp ? { preferredIdeApp } : {}),
    };
  } catch {
    return { themePreference: "light" };
  }
}

export function saveAppearanceConfig(filePath: string, config: AppearanceConfig): void {
  const payload: AppearanceConfig = {
    themePreference: isThemePreference(config.themePreference) ? config.themePreference : "light",
    ...(isDesktopLocale(config.locale) ? { locale: config.locale } : {}),
    ...(isWorktreeAppId(config.preferredIdeApp) ? { preferredIdeApp: config.preferredIdeApp } : {}),
  };
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const tmpPath = `${filePath}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  fs.writeFileSync(tmpPath, JSON.stringify(payload, null, 2) + "\n", { mode: 0o600 });
  fs.renameSync(tmpPath, filePath);
}
