// @vitest-environment happy-dom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  LOCALE_EVENT,
  LOCALE_STORAGE_KEY,
  type Locale,
  applyLocale,
  getStoredLocale,
  resolveLocale,
  txStatic,
  useLocale,
} from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const originalNavigatorLanguage = Object.getOwnPropertyDescriptor(
  Navigator.prototype,
  "language",
);

function setNavigatorLanguage(lang: string): void {
  Object.defineProperty(window.navigator, "language", {
    configurable: true,
    value: lang,
  });
}

afterEach(() => {
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  document.documentElement.lang = "";
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  if (originalNavigatorLanguage) {
    Object.defineProperty(window.navigator, "language", originalNavigatorLanguage);
  } else {
    delete (window.navigator as unknown as { language?: string }).language;
  }
  vi.restoreAllMocks();
});

describe("i18n foundation", () => {
  it("reads and validates stored locale from localStorage", () => {
    expect(getStoredLocale()).toBeNull();

    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    expect(getStoredLocale()).toBe("zh");

    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    expect(getStoredLocale()).toBe("en");

    window.localStorage.setItem(LOCALE_STORAGE_KEY, "fr");
    expect(getStoredLocale()).toBeNull();
  });

  it("falls back to navigator.language when storage is unset, defaulting to en for non-zh", () => {
    setNavigatorLanguage("en-US");
    expect(resolveLocale()).toBe("en");

    setNavigatorLanguage("zh-CN");
    expect(resolveLocale()).toBe("zh");

    setNavigatorLanguage("ZH-Hant-TW");
    expect(resolveLocale()).toBe("zh");

    // Explicit stored value always overrides navigator.language
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    expect(resolveLocale()).toBe("en");
    expect(resolveLocale("zh")).toBe("zh");
    expect(resolveLocale(null)).toBe("zh");

    setNavigatorLanguage("ja-JP");
    expect(resolveLocale(null)).toBe("en");
  });

  it("persists locale, updates <html lang>, calls looperDesktop.setLocale, and dispatches LOCALE_EVENT", () => {
    const setLocaleBridge = vi.fn(async () => {});
    (window as unknown as { looperDesktop?: { setLocale?: (locale: Locale) => unknown } }).looperDesktop = {
      setLocale: setLocaleBridge,
    };

    const seen: Locale[] = [];
    const listener = (event: Event) => {
      const detail = (event as CustomEvent<{ locale: Locale }>).detail;
      seen.push(detail.locale);
    };
    window.addEventListener(LOCALE_EVENT, listener);
    try {
      expect(applyLocale("zh")).toBe("zh");
      expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("zh");
      expect(document.documentElement.lang).toBe("zh-CN");
      expect(setLocaleBridge).toHaveBeenCalledWith("zh");

      expect(applyLocale("en")).toBe("en");
      expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("en");
      expect(document.documentElement.lang).toBe("en");
      expect(setLocaleBridge).toHaveBeenCalledWith("en");

      expect(seen).toEqual(["zh", "en"]);
    } finally {
      window.removeEventListener(LOCALE_EVENT, listener);
    }
  });

  it("translates static strings via txStatic using explicit or resolved locale", () => {
    setNavigatorLanguage("en-US");
    expect(txStatic("本地服务", "Local Looper")).toBe("Local Looper");
    expect(txStatic("本地服务", "Local Looper", "zh")).toBe("本地服务");

    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    expect(txStatic("运行中", "Running")).toBe("运行中");
    expect(txStatic("运行中", "Running", "en")).toBe("Running");
  });

  it("syncs useLocale across sibling components, updates <html lang>, and reacts to external events", async () => {
    setNavigatorLanguage("en-US");

    function First() {
      const { locale, isZh, setLocale, tx } = useLocale();
      return createElement(
        "div",
        null,
        createElement("span", { id: "first" }, `${locale}:${isZh ? "1" : "0"}:${tx("中文", "English")}`),
        createElement("button", { id: "to-zh", type: "button", onClick: () => setLocale("zh") }, "zh"),
      );
    }

    function Second() {
      const { locale, isZh, tx } = useLocale();
      return createElement("div", { id: "second" }, `${locale}:${isZh ? "1" : "0"}:${tx("确认", "Confirm")}`);
    }

    const host = document.createElement("div");
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(createElement("div", null, createElement(First), createElement(Second)));
      });

      expect(document.documentElement.lang).toBe("en");
      expect(host.querySelector("#first")?.textContent).toBe("en:0:English");
      expect(host.querySelector("#second")?.textContent).toBe("en:0:Confirm");

      await act(async () => {
        (host.querySelector("#to-zh") as HTMLButtonElement | null)?.click();
      });

      expect(document.documentElement.lang).toBe("zh-CN");
      expect(host.querySelector("#first")?.textContent).toBe("zh:1:中文");
      expect(host.querySelector("#second")?.textContent).toBe("zh:1:确认");

      // Simulate external change from desktop shell menu via LOCALE_EVENT
      await act(async () => {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
        window.dispatchEvent(new CustomEvent(LOCALE_EVENT, { detail: { locale: "en" } }));
      });

      expect(document.documentElement.lang).toBe("en");
      expect(host.querySelector("#first")?.textContent).toBe("en:0:English");
      expect(host.querySelector("#second")?.textContent).toBe("en:0:Confirm");

      // Simulate cross-tab storage event
      await act(async () => {
        window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
        window.dispatchEvent(new StorageEvent("storage", { key: LOCALE_STORAGE_KEY, newValue: "zh" }));
      });

      expect(document.documentElement.lang).toBe("zh-CN");
      expect(host.querySelector("#first")?.textContent).toBe("zh:1:中文");
      expect(host.querySelector("#second")?.textContent).toBe("zh:1:确认");
    } finally {
      await act(async () => {
        root.unmount();
      });
    }
  });
});
