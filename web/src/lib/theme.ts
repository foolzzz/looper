import { useCallback, useEffect, useState } from "react";

export type ThemePreference = "dark" | "light" | "system";
export type ResolvedTheme = "dark" | "light";

export const THEME_STORAGE_KEY = "looper.theme";
const THEME_EVENT = "looper:theme-change";

function isThemePreference(value: string | null): value is ThemePreference {
  return value === "dark" || value === "light" || value === "system";
}

export function getStoredThemePreference(): ThemePreference {
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    return isThemePreference(raw) ? raw : "light";
  } catch {
    return "light";
  }
}

export function resolveTheme(preference: ThemePreference): ResolvedTheme {
  if (preference === "light" || preference === "dark") {
    return preference;
  }
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  return "light";
}

export function applyThemePreference(preference: ThemePreference): ResolvedTheme {
  const resolved = resolveTheme(preference);
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, preference);
  } catch {
    // Storage unavailable (private mode / sandbox): still apply for this session.
  }
  if (typeof document !== "undefined") {
    document.documentElement.dataset.theme = resolved;
    document.documentElement.style.colorScheme = resolved;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute("content", resolved === "light" ? "#f1f0ec" : "#151518");
    }
  }
  if (typeof window !== "undefined") {
    void window.looperDesktop?.setTheme?.(preference);
    window.dispatchEvent(new CustomEvent(THEME_EVENT, { detail: { preference, resolved } }));
  }
  return resolved;
}

export function useThemePreference(): {
  preference: ThemePreference;
  resolvedTheme: ResolvedTheme;
  setPreference: (next: ThemePreference) => void;
} {
  const [preference, setPreferenceState] = useState<ThemePreference>(getStoredThemePreference);
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>(() =>
    resolveTheme(getStoredThemePreference()),
  );

  useEffect(() => {
    const resolved = applyThemePreference(preference);
    setResolvedTheme(resolved);
  }, [preference]);

  useEffect(() => {
    if (preference !== "system" || typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const mq = window.matchMedia("(prefers-color-scheme: light)");
    const onChange = () => {
      setResolvedTheme(applyThemePreference("system"));
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [preference]);

  useEffect(() => {
    const onExternal = (event: Event) => {
      const detail = (event as CustomEvent<{ preference?: ThemePreference; resolved?: ResolvedTheme }>).detail;
      if (detail?.preference && detail.preference !== preference) {
        setPreferenceState(detail.preference);
      }
      if (detail?.resolved) {
        setResolvedTheme(detail.resolved);
      }
    };
    window.addEventListener(THEME_EVENT, onExternal);
    return () => window.removeEventListener(THEME_EVENT, onExternal);
  }, [preference]);

  const setPreference = useCallback((next: ThemePreference) => {
    setPreferenceState(next);
  }, []);

  return { preference, resolvedTheme, setPreference };
}
