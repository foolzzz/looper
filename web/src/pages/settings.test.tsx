// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  LOCALE_EVENT,
  LOCALE_STORAGE_KEY,
  applyLocale,
  getStoredLocale,
  resolveLocale,
  txStatic,
} from "@/lib/i18n";
import {
  SETTINGS_GROUPS,
  SETTINGS_PAGES,
  settingsGroupLabel,
  settingsPageDescription,
  settingsPageLabel,
} from "@/lib/settings-pages";
import { SettingsPage } from "@/pages/settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("i18n helpers & settings-pages metadata", () => {
  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    document.documentElement.lang = "";
    delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
    vi.restoreAllMocks();
  });

  it("resolves locale from storage or navigator.language and applies changes across DOM, events, and desktop bridge", () => {
    expect(getStoredLocale()).toBeNull();
    expect(resolveLocale()).toBe("en");
    expect(txStatic("中文", "English")).toBe("English");

    const setLocaleDesktop = vi.fn();
    (window as unknown as { looperDesktop?: { setLocale: (l: string) => void } }).looperDesktop = {
      setLocale: setLocaleDesktop,
    };
    const events: string[] = [];
    const listener = (event: Event) => {
      events.push((event as CustomEvent<{ locale: string }>).detail.locale);
    };
    window.addEventListener(LOCALE_EVENT, listener);

    try {
      expect(applyLocale("zh")).toBe("zh");
      expect(getStoredLocale()).toBe("zh");
      expect(resolveLocale()).toBe("zh");
      expect(txStatic("中文", "English")).toBe("中文");
      expect(document.documentElement.lang).toBe("zh-CN");
      expect(setLocaleDesktop).toHaveBeenCalledWith("zh");
      expect(events).toEqual(["zh"]);

      expect(applyLocale("en")).toBe("en");
      expect(document.documentElement.lang).toBe("en");
      expect(setLocaleDesktop).toHaveBeenCalledWith("en");
      expect(events).toEqual(["zh", "en"]);
    } finally {
      window.removeEventListener(LOCALE_EVENT, listener);
    }
  });

  it("detects zh browser language when no locale is stored", () => {
    const spy = vi.spyOn(window.navigator, "language", "get").mockReturnValue("zh-CN");
    expect(getStoredLocale()).toBeNull();
    expect(resolveLocale()).toBe("zh");
    spy.mockRestore();
  });

  it("provides bilingual labels and descriptions for every Settings page and covers all pages in SETTINGS_GROUPS", () => {
    const groupedIds = SETTINGS_GROUPS.flatMap((group) => [...group.pages]);
    const pageIds = SETTINGS_PAGES.map((page) => page.id);
    expect(new Set(groupedIds).size).toBe(pageIds.length);
    expect([...groupedIds].sort()).toEqual([...pageIds].sort());

    for (const page of SETTINGS_PAGES) {
      expect(page.label.length).toBeGreaterThan(0);
      expect(page.labelEn.length).toBeGreaterThan(0);
      expect(page.labelZh.length).toBeGreaterThan(0);
      expect(page.descriptionEn.length).toBeGreaterThan(0);
      expect(page.descriptionZh.length).toBeGreaterThan(0);
      expect(settingsPageLabel(page, "en")).toBe(page.labelEn);
      expect(settingsPageLabel(page, "zh")).toBe(page.labelZh);
      expect(settingsPageLabel(page.id, "en")).toBe(page.labelEn);
      expect(settingsPageLabel(page.id, "zh")).toBe(page.labelZh);
      expect(settingsPageDescription(page.id, "en")).toBe(page.descriptionEn);
      expect(settingsPageDescription(page.id, "zh")).toBe(page.descriptionZh);
    }

    // Legacy 1-arg signature preserves exact stored label.
    expect(settingsPageLabel("cost")).toBe("花费");
    expect(settingsPageLabel("cost", "en")).toBe("Cost");
    expect(settingsPageLabel("cost", "zh")).toBe("花费控制");
    expect(settingsGroupLabel(SETTINGS_GROUPS[0], "zh")).toBe("模型与供应商");
    expect(settingsGroupLabel(SETTINGS_GROUPS[0], "en")).toBe("Models & Providers");
  });
});

describe("SettingsPage language switcher & grouped navigation", () => {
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
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  it("switches Settings header, grouped navigation, and Shortcuts panel live between zh and en", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    act(() => root.render(<SettingsPage sub="shortcuts" />));

    // Defaults to English under happy-dom navigator.language (en-US).
    expect(container.querySelector("h1")?.textContent).toBe("Shortcuts");
    expect(container.textContent).toContain("Interface Language");
    expect(container.textContent).toContain("System & Access");
    expect(container.textContent).toContain("Workbench Keyboard Shortcuts");
    expect(
      container.querySelector<HTMLButtonElement>('button[data-locale-option="en"]')?.getAttribute("aria-pressed"),
    ).toBe("true");

    // Click 中文 (简体) in the top segmented switcher.
    const zhButton = container.querySelector<HTMLButtonElement>('button[data-locale-option="zh"]')!;
    act(() => zhButton.click());

    expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("zh");
    expect(document.documentElement.lang).toBe("zh-CN");
    expect(zhButton.getAttribute("aria-pressed")).toBe("true");
    expect(container.querySelector("h1")?.textContent).toBe("快捷键");
    expect(container.textContent).toContain("界面语言");
    expect(container.textContent).toContain("系统与接入");
    expect(container.textContent).toContain("在当前浏览器中自定义工作台快捷键");
    expect(container.textContent).toContain("工作台键盘快捷键");
    expect(container.textContent).toContain("命令面板");

    // Click English to switch back.
    const enButton = container.querySelector<HTMLButtonElement>('button[data-locale-option="en"]')!;
    act(() => enButton.click());

    expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("en");
    expect(document.documentElement.lang).toBe("en");
    expect(container.querySelector("h1")?.textContent).toBe("Shortcuts");
    expect(container.textContent).toContain("Workbench Keyboard Shortcuts");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("syncs locale changes arriving from another tab via storage events", () => {
    act(() => root.render(<SettingsPage sub="shortcuts" />));
    expect(container.querySelector("h1")?.textContent).toBe("Shortcuts");

    act(() => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
      window.dispatchEvent(new StorageEvent("storage", { key: LOCALE_STORAGE_KEY, newValue: "zh" }));
    });
    expect(container.querySelector("h1")?.textContent).toBe("快捷键");
  });

  it("filters across all 22 Settings pages by id, bilingual labels, and descriptions, with clear button and empty state", () => {
    act(() => root.render(<SettingsPage sub="shortcuts" />));

    const input = container.querySelector<HTMLInputElement>("input[data-settings-filter-input]")!;
    expect(input).not.toBeNull();
    expect(input.placeholder).toBe("Filter settings…");
    expect(container.querySelector("[data-settings-search-result]")).toBeNull();

    const setInputValue = (value: string) => {
      act(() => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    };

    // Match by description keyword (HMAC-SHA256 -> webhooks)
    setInputValue("HMAC-SHA256");
    const webhookPill = container.querySelector<HTMLAnchorElement>('a[data-settings-search-result="webhooks"]')!;
    expect(webhookPill).not.toBeNull();
    expect(webhookPill.getAttribute("href")).toBe("#settings/webhooks");

    // Match by Chinese label while UI is in EN
    setInputValue("托管浏览器");
    const browserPill = container.querySelector<HTMLAnchorElement>('a[data-settings-search-result="browser"]')!;
    expect(browserPill).not.toBeNull();
    expect(browserPill.getAttribute("href")).toBe("#settings/browser");

    // Match by page id
    setInputValue("gateway");
    expect(container.querySelector<HTMLAnchorElement>('a[data-settings-search-result="gateway"]')?.getAttribute("href")).toBe(
      "#settings/gateway",
    );

    // Empty state on unmatched query
    setInputValue("zzzz-no-such-setting");
    expect(container.querySelector("[data-settings-search-result]")).toBeNull();
    expect(container.querySelector("[data-settings-filter-empty]")?.textContent).toContain("No matching settings found.");

    // Clear button resets query & hides results region
    const clearBtn = container.querySelector<HTMLButtonElement>("button[data-settings-filter-clear]")!;
    expect(clearBtn).not.toBeNull();
    act(() => clearBtn.click());
    expect(input.value).toBe("");
    expect(container.querySelector("[data-settings-filter-empty]")).toBeNull();

    // Pressing Escape also clears query
    setInputValue("gateway");
    expect(container.querySelector('a[data-settings-search-result="gateway"]')).not.toBeNull();
    act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(input.value).toBe("");
    expect(container.querySelector("[data-settings-search-result]")).toBeNull();
  });
});
