// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { LOCALE_STORAGE_KEY, applyLocale } from "@/lib/i18n";
import { EngineSettingsSection } from "./engine-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

afterEach(() => {
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  vi.unstubAllGlobals();
});

it("shows the built-in record and keeps it until an explicit confirmed save succeeds (en default)", async () => {
  let writes = 0; let confirms = 0;
  const setting = (value: string, source: string) => ({ failure_typing: { value, source, built_in: "record" } });
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/get")) return Response.json({ status: "ok", result: setting("record", "built-in") });
    if (path.endsWith("/confirm")) { confirms++; return Response.json({ status: "ok", result: setting("act", "setting") }); }
    writes++; return Response.json({ status: "needs_confirmation", confirmation_id: "engine", expires_in_seconds: 600, impact: "Enable bounded retries" }, { status: 202 });
  }));
  const host = document.createElement("div"); document.body.append(host); const root = createRoot(host);
  const button = (text: string) => [...host.querySelectorAll<HTMLButtonElement>("button")].find(b => b.textContent === text)!;
  try {
    await act(async () => root.render(<EngineSettingsSection />));
    expect(host.textContent).toContain("Engine failure handling");
    expect(host.textContent).toContain("Current: record");
    expect(host.textContent).toContain("Source: Built-in default");
    expect(host.textContent).toContain("Use built-in default (record)");
    expect(writes).toBe(0);
    const select = host.querySelector("select")!;
    await act(async () => { select.value = "act"; select.dispatchEvent(new Event("change", { bubbles: true })); });
    await act(async () => button("Save mode").click());
    expect(host.textContent).toContain("Current: record"); expect(confirms).toBe(0);
    await act(async () => button("Cancel").click());
    expect(confirms).toBe(0);
    await act(async () => button("Save mode").click());
    await act(async () => button("Confirm save").click());
    expect(confirms).toBe(1);
    expect(host.textContent).toContain("Current: act");
    expect(host.textContent).toContain("Source: System setting");
  } finally { act(() => root.unmount()); host.remove(); }
});

it("renders and switches cleanly between zh and en locales", async () => {
  window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
  let confirms = 0;
  const setting = (value: string, source: string) => ({ failure_typing: { value, source, built_in: "record" } });
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/get")) return Response.json({ status: "ok", result: setting("record", "built-in") });
    if (path.endsWith("/confirm")) { confirms++; return Response.json({ status: "ok", result: setting("act", "setting") }); }
    return Response.json({ status: "needs_confirmation", confirmation_id: "engine", expires_in_seconds: 600, impact: "Enable bounded retries" }, { status: 202 });
  }));
  const host = document.createElement("div"); document.body.append(host); const root = createRoot(host);
  const button = (text: string) => [...host.querySelectorAll<HTMLButtonElement>("button")].find(b => b.textContent === text)!;
  try {
    await act(async () => root.render(<EngineSettingsSection />));
    expect(host.textContent).toContain("引擎失败处理");
    expect(host.textContent).toContain("当前：record");
    expect(host.textContent).toContain("来源：内置默认");
    expect(host.textContent).toContain("使用内置默认（record）");

    const select = host.querySelector("select")!;
    await act(async () => { select.value = "act"; select.dispatchEvent(new Event("change", { bubbles: true })); });
    await act(async () => button("保存模式").click());
    expect(host.textContent).toContain("确认保存");
    expect(host.textContent).toContain("取消");

    await act(async () => { applyLocale("en"); });
    expect(host.textContent).toContain("Engine failure handling");
    expect(host.textContent).toContain("Confirm save");
    expect(host.textContent).toContain("Cancel");

    await act(async () => { applyLocale("zh"); });
    await act(async () => button("确认保存").click());
    expect(confirms).toBe(1);
    expect(host.textContent).toContain("当前：act");
    expect(host.textContent).toContain("来源：系统设置");
  } finally { act(() => root.unmount()); host.remove(); }
});
