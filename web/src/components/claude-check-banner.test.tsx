// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ClaudeCheckBanner } from "@/components/claude-check-banner";
import { type SelfCheck } from "@/lib/api";
import { redactDisplay } from "@/lib/attention-display";
import { applyLocale } from "@/lib/i18n";
import cases from "@/test-fixtures/attention-redaction.json";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

beforeEach(() => {
  window.localStorage.clear();
  applyLocale("zh");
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

it.each(cases)("renders the server's safe detail in the single-line bar for $name", async ({ expected, secrets }) => {
  stubChecks([
    { id: "claude_login", label: "Synthetic login", status: "fail", detail: expected, fix: expected },
  ]);
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    const bar = host.querySelector('[role="alert"][data-compact-alert-bar="true"]');
    expect(bar).not.toBeNull();
    expect(bar?.textContent).toContain(`Synthetic login: ${expected}`);
    for (const secret of secrets) {
      expect(host.innerHTML).not.toContain(secret);
    }
  } finally {
    act(() => root.unmount());
  }
});

it("collapses multiple failures into a single-line compact alert bar linking to #work/view/incidents", async () => {
  stubChecks([
    { id: "ttadk", label: "TTADK", status: "fail", detail: "TTADK has no valid sign-in", fix: "run login" },
    { id: "cursor_login", label: "Cursor login", status: "fail", detail: "Not signed in", fix: "Run login" },
    { id: "channel_down:channel-lark", label: "Channel channel-lark", status: "fail", detail: "Down for 15 minutes", fix: "" },
    { id: "process_confinement", label: "Process confinement", status: "fail", detail: "Host cannot enforce confinement", fix: "run looper doctor" },
  ]);
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    const bar = host.querySelector('[role="alert"][data-compact-alert-bar="true"]');
    expect(bar).not.toBeNull();
    // Strictly a single headline paragraph, never a multi-line wall of text.
    const paragraphs = bar!.querySelectorAll("p");
    expect(paragraphs).toHaveLength(1);
    expect(paragraphs[0].className).toContain("truncate");
    expect(paragraphs[0].textContent).toContain("TTADK: TTADK has no valid sign-in");
    expect(bar!.textContent).toContain("共 4 项");

    const link = bar!.querySelector<HTMLAnchorElement>('a[href="#work/view/incidents"]');
    expect(link).not.toBeNull();
    expect(link!.textContent).toContain("查看故障台账");
  } finally {
    act(() => root.unmount());
  }
});

it("dismisses visible alerts, persists in localStorage across reload, and restores cleanly", async () => {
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
    const dismissButton = host.querySelector<HTMLButtonElement>('button[aria-label="收起告警栏"]')!;
    expect(dismissButton).not.toBeNull();

    await act(async () => dismissButton.click());
    expect(host.querySelector('[role="alert"]')).toBeNull();
    const statusBar = host.querySelector('[role="status"]')!;
    expect(statusBar.textContent).toContain("已隐藏 1 条系统提示 · 展开");
    expect(statusBar.querySelector('a[href="#work/view/incidents"]')).not.toBeNull();

    const stored = JSON.parse(window.localStorage.getItem("looper.check_banner.dismissed") ?? "[]");
    expect(stored).toEqual([`${check.id}:${check.status}:${check.detail}`]);

    // Simulate reload with persisted localStorage.
    await act(async () => root.unmount());
    root = createRoot(host);
    await act(async () => root.render(<ClaudeCheckBanner />));
    expect(host.querySelector('[role="alert"]')).toBeNull();
    const expandButton = host.querySelector<HTMLButtonElement>('button[aria-label="展开已隐藏的系统提示"]')!;
    expect(expandButton).not.toBeNull();

    await act(async () => expandButton.click());
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("TTADK: TTADK has no valid sign-in on this machine");
    expect(window.localStorage.getItem("looper.check_banner.dismissed")).toBeNull();
  } finally {
    act(() => root.unmount());
  }
});

it("re-surfaces automatically when an alert detail changes on the next poll and supports English copy", async () => {
  vi.useFakeTimers();
  applyLocale("en");
  let checks: SelfCheck[] = [
    { id: "ttadk", label: "TTADK", status: "fail", detail: "TTADK has no valid sign-in", fix: "run login" },
    { id: "cursor_login", label: "Cursor login", status: "fail", detail: "Not signed in", fix: "run login" },
  ];
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: { checks } })));
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ClaudeCheckBanner />));
    expect(host.textContent).toContain("View incidents");
    const dismissButton = host.querySelector<HTMLButtonElement>('button[aria-label="Dismiss alert bar"]')!;
    await act(async () => dismissButton.click());
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("2 hidden alerts · Expand");

    // Change detail of the first alert -> re-surfaces as single-line compact bar with +1 hidden indicator.
    checks = [
      { ...checks[0], detail: "`ttadk` is not on PATH" },
      checks[1],
    ];
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    const bar = host.querySelector('[role="alert"][data-compact-alert-bar="true"]')!;
    expect(bar).not.toBeNull();
    expect(bar.textContent).toContain("TTADK: `ttadk` is not on PATH");
    expect(bar.textContent).toContain("+1 hidden");
  } finally {
    act(() => root.unmount());
  }
});
