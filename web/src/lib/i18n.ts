import { useCallback, useEffect, useState } from "react";

export type Locale = "zh" | "en";

export const LOCALE_STORAGE_KEY = "looper.locale";
export const LOCALE_EVENT = "looper:locale-change";

function isLocale(value: string | null | undefined): value is Locale {
  return value === "zh" || value === "en";
}

export function getStoredLocale(): Locale | null {
  try {
    const raw = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    return isLocale(raw) ? raw : null;
  } catch {
    return null;
  }
}

export function isExplicitEnglish(): boolean {
  return getStoredLocale() === "en";
}

export function resolveLocale(stored: Locale | null = getStoredLocale()): Locale {
  if (isLocale(stored)) return stored;
  if (typeof navigator !== "undefined" && typeof navigator.language === "string") {
    return navigator.language.toLowerCase().startsWith("zh") ? "zh" : "en";
  }
  return "zh";
}

export function applyLocale(locale: Locale): Locale {
  try {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  } catch {
    // Storage unavailable (private mode / sandbox): still apply for this session.
  }
  if (typeof document !== "undefined") {
    document.documentElement.lang = locale === "zh" ? "zh-CN" : "en";
    document.documentElement.dataset.locale = locale;
  }
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(LOCALE_EVENT, { detail: { locale } }));
  }
  return locale;
}

export function txStatic(zh: string, en: string, locale: Locale = resolveLocale()): string {
  return locale === "zh" ? zh : en;
}

export function useLocale(): {
  locale: Locale;
  storedLocale: Locale | null;
  setLocale: (next: Locale) => void;
  tx: (zh: string, en: string) => string;
} {
  const [storedLocale, setStoredLocale] = useState<Locale | null>(getStoredLocale);
  const locale = resolveLocale(storedLocale);

  useEffect(() => {
    const onLocaleEvent = (event: Event) => {
      const detail = (event as CustomEvent<{ locale?: Locale }>).detail;
      if (isLocale(detail?.locale)) {
        setStoredLocale(detail.locale);
      } else {
        setStoredLocale(getStoredLocale());
      }
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === LOCALE_STORAGE_KEY) {
        setStoredLocale(getStoredLocale());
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
    setStoredLocale(next);
  }, []);

  const tx = useCallback((zh: string, en: string) => (locale === "zh" ? zh : en), [locale]);

  return { locale, storedLocale, setLocale, tx };
}

/**
 * Work shell & Sidebar locale hook: defaults to Chinese when `looper.locale` is unset so
 * Chinese-first Work surfaces stay consistent and existing unit/E2E tests remain green,
 * while explicit `EN` / `中文` choices immediately switch 100% of copy.
 */
export function useWorkLocale(): {
  locale: Locale;
  explicitLocale: Locale | null;
  setLocale: (next: Locale) => void;
  tx: (zh: string, en: string) => string;
} {
  const { storedLocale, setLocale } = useLocale();
  const locale: Locale = storedLocale === "en" ? "en" : "zh";
  const tx = useCallback((zh: string, en: string) => (locale === "zh" ? zh : en), [locale]);
  return { locale, explicitLocale: storedLocale, setLocale, tx };
}
