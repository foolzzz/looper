import { useCallback, useEffect, useState } from "react";

export type Locale = "zh" | "en";

export const LOCALE_STORAGE_KEY = "looper.locale";
export const LOCALE_EVENT = "looper:locale-change";

function isLocale(value: unknown): value is Locale {
  return value === "zh" || value === "en";
}

export function getStoredLocale(): Locale | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    const raw = window.localStorage.getItem(LOCALE_STORAGE_KEY);
    return isLocale(raw) ? raw : null;
  } catch {
    return null;
  }
}

export function resolveLocale(stored: Locale | null = getStoredLocale()): Locale {
  if (stored === "zh" || stored === "en") {
    return stored;
  }
  if (
    typeof navigator !== "undefined" &&
    typeof navigator.language === "string" &&
    navigator.language.toLowerCase().startsWith("zh")
  ) {
    return "zh";
  }
  return "en";
}

export function applyLocale(next: Locale): Locale {
  try {
    if (typeof window !== "undefined") {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, next);
    }
  } catch {
    // Storage unavailable (private mode / sandbox): still apply for this session.
  }
  if (typeof document !== "undefined") {
    document.documentElement.lang = next === "zh" ? "zh-CN" : "en";
  }
  if (typeof window !== "undefined") {
    try {
      void (
        window as unknown as {
          looperDesktop?: { setLocale?: (locale: Locale) => unknown };
        }
      ).looperDesktop?.setLocale?.(next);
    } catch {
      // Ignore bridge failures outside desktop environments.
    }
    window.dispatchEvent(new CustomEvent(LOCALE_EVENT, { detail: { locale: next } }));
  }
  return next;
}

export function txStatic(zh: string, en: string, locale: Locale = resolveLocale()): string {
  return locale === "zh" ? zh : en;
}

export function useLocale(): {
  locale: Locale;
  isZh: boolean;
  setLocale: (next: Locale) => void;
  tx: (zh: string, en: string) => string;
} {
  const [locale, setLocaleState] = useState<Locale>(() => resolveLocale());

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.documentElement.lang = locale === "zh" ? "zh-CN" : "en";
    }
  }, [locale]);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const onLocaleEvent = (event: Event) => {
      const detail = (event as CustomEvent<{ locale?: unknown }>).detail;
      if (isLocale(detail?.locale)) {
        setLocaleState(detail.locale);
      } else {
        setLocaleState(resolveLocale());
      }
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
    setLocaleState(next);
    applyLocale(next);
  }, []);

  const tx = useCallback(
    (zh: string, en: string) => (locale === "zh" ? zh : en),
    [locale],
  );

  return {
    locale,
    isZh: locale === "zh",
    setLocale,
    tx,
  };
}
