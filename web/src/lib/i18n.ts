import { useCallback, useEffect, useState } from "react";

export type Locale = "zh" | "en";

export const LOCALE_STORAGE_KEY = "looper.locale";
export const LOCALE_EVENT = "looper:locale-change";

function isLocale(value: unknown): value is Locale {
  return value === "zh" || value === "en";
}

/** Stored user locale preference from localStorage, or null when unset/unavailable. */
export function getStoredLocale(): Locale | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    return isLocale(raw) ? raw : null;
  } catch {
    return null;
  }
}

/** Active locale: stored preference first, otherwise browser language (`zh*` -> `"zh"`, else `"en"`). */
export function resolveLocale(): Locale {
  const stored = getStoredLocale();
  if (stored) return stored;
  if (typeof navigator !== "undefined" && typeof navigator.language === "string") {
    return navigator.language.toLowerCase().startsWith("zh") ? "zh" : "en";
  }
  return "en";
}

/** Persist the locale, sync `<html lang>`, and notify listeners in the current tab. */
export function applyLocale(locale: Locale): void {
  if (typeof window !== "undefined") {
    try {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
    } catch {
      // Storage may be unavailable in restricted contexts.
    }
  }
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = locale === "zh" ? "zh-CN" : "en";
  }
  if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
    window.dispatchEvent(new CustomEvent<Locale>(LOCALE_EVENT, { detail: locale }));
  }
}

/** Non-hook helper for bilingual strings. */
export function txStatic(zh: string, en: string, locale: Locale = resolveLocale()): string {
  return locale === "zh" ? zh : en;
}

/** Reactive locale hook subscribed to in-tab locale changes and cross-tab storage updates. */
export function useLocale() {
  const [locale, setLocaleState] = useState<Locale>(() => resolveLocale());

  useEffect(() => {
    if (typeof window === "undefined") return;
    const onLocaleEvent = (event: Event) => {
      const detail = (event as CustomEvent<unknown>).detail;
      setLocaleState(isLocale(detail) ? detail : resolveLocale());
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === LOCALE_STORAGE_KEY) {
        setLocaleState(resolveLocale());
      }
    };
    window.addEventListener(LOCALE_EVENT, onLocaleEvent);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(LOCALE_EVENT, onLocaleEvent);
      window.removeEventListener("storage", onStorage);
    };
  }, []);

  const setLocale = useCallback((next: Locale) => {
    applyLocale(next);
    setLocaleState(next);
  }, []);

  const tx = useCallback((zh: string, en: string) => (locale === "zh" ? zh : en), [locale]);

  return {
    locale,
    setLocale,
    tx,
    isZh: locale === "zh",
  };
}
