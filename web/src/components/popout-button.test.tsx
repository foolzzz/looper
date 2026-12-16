// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PopoutButton } from "@/components/popout-button";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";
import { isPopoutWindow, openPopoutWindow } from "@/lib/popout";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  window.history.replaceState({}, "", "/");
  window.localStorage.clear();
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.history.replaceState({}, "", "/");
  window.localStorage.clear();
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  vi.restoreAllMocks();
});

describe("popout utilities", () => {
  it("detects ?popout=1 accurately via isPopoutWindow()", () => {
    expect(isPopoutWindow()).toBe(false);

    window.history.replaceState({}, "", "/?popout=0#gates");
    expect(isPopoutWindow()).toBe(false);

    window.history.replaceState({}, "", "/?foo=bar&popout=1#work/view/gates");
    expect(isPopoutWindow()).toBe(true);
  });

  it("uses Electron window.looperDesktop.openPopout when present and falls back to window.open in browsers", async () => {
    window.history.replaceState({}, "", "/dashboard");
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    const browserOk = await openPopoutWindow({
      key: "gates",
      routeHash: "work/view/gates",
      title: "User Gates",
    });
    expect(browserOk).toBe(true);
    expect(openSpy).toHaveBeenCalledWith(
      "/dashboard?popout=1#work/view/gates",
      "gates",
      "noopener,width=1080,height=820",
    );

    const openPopout = vi.fn().mockResolvedValue({ ok: true, reused: false });
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { openPopout };

    const electronOk = await openPopoutWindow({
      key: "preview:t-42",
      routeHash: "#work/task/t-42",
      title: "Live Preview",
    });
    expect(electronOk).toBe(true);
    expect(openPopout).toHaveBeenCalledWith({
      key: "preview:t-42",
      routeHash: "#work/task/t-42",
      title: "Live Preview",
    });
    expect(openSpy).toHaveBeenCalledTimes(1);

    // Electron failure propagates false without crashing
    openPopout.mockResolvedValueOnce({ ok: false, error: "cross-origin" });
    expect(
      await openPopoutWindow({ key: "bad", routeHash: "work/view/gates" }),
    ).toBe(false);
  });
});

describe("PopoutButton", () => {
  it("returns null when already inside a ?popout=1 window", async () => {
    window.history.replaceState({}, "", "/?popout=1#work/view/gates");
    await act(async () => {
      root.render(<PopoutButton popoutKey="gates" routeHash="work/view/gates" />);
    });
    expect(host.querySelector("button")).toBeNull();
  });

  it("renders bilingual icon button and triggers Electron or browser pop-out on click", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    const openPopout = vi.fn().mockResolvedValue({ ok: true, reused: true });
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { openPopout };

    await act(async () => {
      root.render(
        <PopoutButton
          popoutKey="gates"
          routeHash="work/view/gates"
          title="待确认门禁"
          className="custom-popout"
        />,
      );
    });

    const btn = host.querySelector<HTMLButtonElement>("button")!;
    expect(btn).toBeTruthy();
    expect(btn.getAttribute("aria-label")).toBe("独立窗口打开");
    expect(btn.getAttribute("title")).toBe("独立窗口打开");
    expect(btn.className).toContain("custom-popout");

    await act(async () => {
      btn.click();
    });
    expect(openPopout).toHaveBeenCalledWith({
      key: "gates",
      routeHash: "#work/view/gates",
      title: "待确认门禁",
    });

    // English locale copy + browser fallback
    delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    await act(async () => {
      applyLocale("en");
      root.render(<PopoutButton popoutKey="preview:t-7" routeHash="work/task/t-7" />);
    });
    const enBtn = host.querySelector<HTMLButtonElement>("button")!;
    expect(enBtn.getAttribute("aria-label")).toBe("Open in pop-out window");
    expect(enBtn.getAttribute("title")).toBe("Open in pop-out window");

    await act(async () => {
      enBtn.click();
    });
    expect(openSpy).toHaveBeenCalledWith(
      "/?popout=1#work/task/t-7",
      "preview:t-7",
      "noopener,width=1080,height=820",
    );
  });
});
