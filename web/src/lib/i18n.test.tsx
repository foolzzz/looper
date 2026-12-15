// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  LOCALE_STORAGE_KEY,
  applyLocale,
  getStoredLocale,
  resolveLocale,
  txStatic,
  useLocale,
} from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function Probe() {
  const { locale, setLocale, tx } = useLocale();
  return (
    <div>
      <span data-locale>{locale}</span>
      <span data-text>{tx("中文", "English")}</span>
      <button type="button" onClick={() => setLocale(locale === "zh" ? "en" : "zh")}>
        toggle
      </button>
    </div>
  );
}

describe("i18n", () => {
  const originalLanguage = Object.getOwnPropertyDescriptor(Navigator.prototype, "language");
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    if (originalLanguage) {
      Object.defineProperty(Navigator.prototype, "language", originalLanguage);
    }
  });

  it("defaults to en when unset and navigator.language is en-US, and zh when navigator.language starts with zh", () => {
    Object.defineProperty(Navigator.prototype, "language", { configurable: true, get: () => "en-US" });
    expect(getStoredLocale()).toBeNull();
    expect(resolveLocale()).toBe("en");
    expect(txStatic("中文", "English")).toBe("English");

    Object.defineProperty(Navigator.prototype, "language", { configurable: true, get: () => "zh-CN" });
    expect(resolveLocale()).toBe("zh");
    expect(txStatic("中文", "English")).toBe("中文");
  });

  it("persists applied locale and updates active hooks reactively", async () => {
    Object.defineProperty(Navigator.prototype, "language", { configurable: true, get: () => "en-US" });
    await act(async () => {
      root.render(<Probe />);
    });
    expect(container.querySelector("[data-locale]")?.textContent).toBe("en");
    expect(container.querySelector("[data-text]")?.textContent).toBe("English");

    await act(async () => {
      applyLocale("zh");
    });
    expect(getStoredLocale()).toBe("zh");
    expect(document.documentElement.lang).toBe("zh-CN");
    expect(container.querySelector("[data-locale]")?.textContent).toBe("zh");
    expect(container.querySelector("[data-text]")?.textContent).toBe("中文");

    await act(async () => {
      container.querySelector("button")!.click();
    });
    expect(getStoredLocale()).toBe("en");
    expect(container.querySelector("[data-text]")?.textContent).toBe("English");
  });
});
