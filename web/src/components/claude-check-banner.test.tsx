// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ClaudeCheckBanner } from "@/components/claude-check-banner";
import { type SelfCheck } from "@/lib/api";
import { redactDisplay } from "@/lib/attention-display";
import cases from "@/test-fixtures/attention-redaction.json";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function stubChecks(checks: SelfCheck[]) {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: { checks } })));
}

it.each(cases)("shares the server redaction rule for $name", ({ input, expected }) => {
  expect(redactDisplay(input)).toBe(expected);
  expect(redactDisplay(expected)).toBe(expected);
});

it.each(cases)("renders the server's safe detail and fix for $name", async ({ expected, secrets }) => {
  // Python's HTTP regression checks this exact response text against the raw input.
  stubChecks([
    { id: "claude_login", label: "Synthetic login", status: "fail", detail: expected, fix: expected },
  ]);
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    expect(host.querySelector('[role="alert"]')?.textContent).toContain(`Synthetic login: ${expected}.`);
    expect(host.textContent).toContain(`To fix: ${expected}`);
    for (const secret of secrets) {
      expect(host.innerHTML).not.toContain(secret);
    }
  } finally {
    act(() => root.unmount());
  }
});

it("shows a process confinement failure without asking for a restart", async () => {
  stubChecks([
    { id: "process_confinement", label: "Process confinement", status: "fail",
      detail: "the host cannot enforce process confinement", fix: "run looper doctor" },
  ]);
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    const text = host.querySelector('[role="alert"]')?.textContent ?? "";
    expect(text).toContain("Process confinement: the host cannot enforce process confinement.");
    expect(text).toContain("looper doctor");
    expect(text).not.toContain("looper serve");
  } finally {
    act(() => root.unmount());
  }
});

it("never renders broken 'To fix:' when fix is empty or whitespace and avoids double periods", async () => {
  stubChecks([
    { id: "ttadk", label: "TTADK", status: "fail", detail: "TTADK has no valid sign-in.", fix: "   " },
    { id: "cursor_login", label: "Cursor login", status: "fail", detail: "Not signed in", fix: "Run cursor-agent login." },
    { id: "channel_down:channel-lark", label: "Channel channel-lark", status: "fail", detail: "Down for 15 minutes", fix: "" },
    { id: "claude_login", label: "Claude login", status: "fail", detail: "Not logged in", fix: "" },
  ]);
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    const items = [...host.querySelectorAll('[role="alert"] p')].map((node) => node.textContent ?? "");
    expect(items).toHaveLength(4);
    expect(items[0]).toContain("TTADK: TTADK has no valid sign-in.");
    expect(items[0]).not.toContain("..");
    expect(items[0]).not.toContain("To fix:");
    expect(items[1]).toContain("To fix: Run cursor-agent login.");
    expect(items[1]).not.toContain("..");
    expect(items[2]).not.toContain("To fix:");
    expect(items[3]).not.toContain("To fix:");
  } finally {
    act(() => root.unmount());
  }
});

it("dismisses a single alert, persists it in localStorage across reload, and restores via expand button", async () => {
  const check: SelfCheck = {
    id: "ttadk",
    label: "TTADK",
    status: "fail",
    detail: "TTADK has no valid sign-in on this machine",
    fix: "run `ttadk auth login sso` in a terminal",
  };
  stubChecks([check]);
  const host = document.createElement("div");
  let root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
    const dismissButton = host.querySelector<HTMLButtonElement>('button[aria-label="关闭告警"]')!;
    expect(dismissButton).not.toBeNull();
    expect(dismissButton.title).toBe("关闭此提示");

    await act(async () => dismissButton.click());
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("已隐藏 1 条系统提示 · 展开");

    const stored = JSON.parse(window.localStorage.getItem("looper.check_banner.dismissed") ?? "[]");
    expect(stored).toEqual([`${check.id}:${check.status}:${check.detail}`]);

    // Simulate reload: unmount and mount fresh instance with persisted localStorage.
    await act(async () => root.unmount());
    root = createRoot(host);
    await act(async () => root.render(<ClaudeCheckBanner />));
    expect(host.querySelector('[role="alert"]')).toBeNull();
    const expandButton = host.querySelector<HTMLButtonElement>('button[aria-label="展开已隐藏的系统提示"]')!;
    expect(expandButton).not.toBeNull();

    // Restore with one click.
    await act(async () => expandButton.click());
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("TTADK: TTADK has no valid sign-in on this machine.");
    expect(host.querySelector('button[aria-label="展开已隐藏的系统提示"]')).toBeNull();
    expect(window.localStorage.getItem("looper.check_banner.dismissed")).toBeNull();
  } finally {
    act(() => root.unmount());
  }
});

it("collapses multiple alerts at once and re-surfaces an alert when its detail changes", async () => {
  vi.useFakeTimers();
  let checks: SelfCheck[] = [
    { id: "ttadk", label: "TTADK", status: "fail", detail: "TTADK has no valid sign-in", fix: "run ttadk auth login sso" },
    { id: "cursor_login", label: "Cursor login", status: "fail", detail: "Not signed in", fix: "run cursor-agent login" },
  ];
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: { checks } })));
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    const hideAll = host.querySelector<HTMLButtonElement>('button[aria-label="隐藏全部告警"]')!;
    expect(hideAll).not.toBeNull();

    await act(async () => hideAll.click());
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("已隐藏 2 条系统提示 · 展开");

    // When one alert's detail changes on the next poll, it surfaces again while the unchanged one stays hidden.
    checks = [
      { ...checks[0], detail: "`ttadk` is not on the server's PATH" },
      checks[1],
    ];
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    const visible = [...host.querySelectorAll('[role="alert"] p')].map((node) => node.textContent ?? "");
    expect(visible).toHaveLength(1);
    expect(visible[0]).toContain("TTADK: `ttadk` is not on the server's PATH.");
    expect(host.querySelector('[role="status"]')?.textContent).toContain("已隐藏 1 条系统提示 · 展开");
  } finally {
    act(() => root.unmount());
  }
});
