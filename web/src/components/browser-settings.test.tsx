// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { BrowserSettingsSection } from "@/components/browser-settings";
import { applyLocale } from "@/lib/i18n";
import { SETTINGS_PAGES, isSettingsPage } from "@/lib/settings-pages";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

const OFF_SETTINGS = { enabled: false, user_chrome: false, desktop: false, retention_days: 7 };
const ON_SETTINGS = { enabled: true, user_chrome: false, desktop: false, retention_days: 7 };
const PROFILE = {
  id: "profile-a",
  directory: "browser/profile-a",
  login_state: "never",
  login_url: null,
  login_hosts: [],
  allowed_hosts: ["docs.example.test"],
  write_hosts: [],
  write_policy: "read_only",
  external_web: false,
  logged_in_at: null,
  updated_at: "2026-12-10T00:00:00Z",
};

it("registers the browser settings page without moving vault", () => {
  expect(isSettingsPage("browser")).toBe(true);
  expect(SETTINGS_PAGES.some((page) => page.id === "browser")).toBe(true);
});

it("loads disabled state via capability settings and enables Mode A via server-side confirmation", async () => {
  applyLocale("en");
  const calls: { url: string; method: string; body?: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    calls.push({ url: String(url), method, body });
    if (String(url) === "/api/v1/system/capability_settings" && body?.action === "get") {
      return Response.json({ status: "ok", result: OFF_SETTINGS });
    }
    if (String(url) === "/api/v1/system/capability_settings" && body?.action === "update") {
      return Response.json(
        {
          status: "needs_confirmation",
          confirmation_id: "c-cap-1",
          expires_in_seconds: 300,
          impact: "Update managed browser capability settings (enabled=True, retention_days=7)?",
        },
        { status: 202 },
      );
    }
    if (String(url) === "/api/v1/confirm" && body?.confirmation_id === "c-cap-1") {
      return Response.json({ status: "ok", result: ON_SETTINGS });
    }
    if (String(url) === "/api/v1/browser/profile_get") {
      return Response.json({ status: "ok", result: PROFILE });
    }
    if (String(url) === "/api/v1/browser/sessions_list") {
      return Response.json({ status: "ok", result: { sessions: [] } });
    }
    if (String(url) === "/api/v1/project_admin/list") {
      return Response.json({ status: "ok", result: { projects: [{ project_id: "p1", name: "Portal", browser: false }] } });
    }
    if (String(url) === "/api/v1/browser/confirmations_list") {
      return Response.json({ status: "ok", result: { confirmations: [] } });
    }
    return Response.json({ status: "error", error: { code: "not_found", message: "unexpected" } }, { status: 404 });
  }));

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<BrowserSettingsSection />));
    expect(host.textContent).toContain("Saved: Disabled");
    expect(host.textContent).not.toContain("Profile Policy (profile-a)");

    const toggle = host.querySelector<HTMLButtonElement>('[role="switch"][aria-label="Enable managed browser"]')!;
    await act(async () => toggle.click());
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Save browser settings")!;
    await act(async () => saveBtn.click());

    const dialog = host.querySelector('[role="dialog"]');
    expect(dialog?.textContent).toContain("Update managed browser capability settings");
    const confirmBtn = [...dialog!.querySelectorAll("button")].find((b) => b.textContent === "Confirm")!;
    await act(async () => confirmBtn.click());

    expect(calls.some((c) => c.url === "/api/v1/system/capability_settings" && c.body?.action === "update")).toBe(true);
    expect(calls.some((c) => c.url === "/api/v1/confirm" && c.body?.confirmation_id === "c-cap-1")).toBe(true);
    expect(calls.some((c) => c.url === "/api/v1/browser/profile_get")).toBe(true);
    expect(host.textContent).toContain("Saved: Enabled");
    expect(host.textContent).toContain("Profile Policy (profile-a)");
    expect(host.textContent).toContain("Project Browser Access");
  } finally {
    act(() => root.unmount());
  }
});

it("confirms profile policy updates, toggles project browser access, and marks login complete", async () => {
  applyLocale("en");
  const calls: { url: string; body?: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    calls.push({ url: String(url), body });
    if (String(url) === "/api/v1/system/capability_settings") {
      return Response.json({ status: "ok", result: ON_SETTINGS });
    }
    if (String(url) === "/api/v1/browser/profile_get") {
      return Response.json({ status: "ok", result: PROFILE });
    }
    if (String(url) === "/api/v1/browser/sessions_list") {
      return Response.json({ status: "ok", result: { sessions: [] } });
    }
    if (String(url) === "/api/v1/project_admin/list") {
      return Response.json({ status: "ok", result: { projects: [{ project_id: "p1", name: "Portal", browser: false }] } });
    }
    if (String(url) === "/api/v1/browser/confirmations_list") {
      return Response.json({ status: "ok", result: { confirmations: [] } });
    }
    if (String(url) === "/api/v1/browser/profile_update") {
      return Response.json(
        { status: "needs_confirmation", confirmation_id: "c-prof-1", expires_in_seconds: 300, impact: "Update profile-a?" },
        { status: 202 },
      );
    }
    if (String(url) === "/api/v1/browser/project_update") {
      return Response.json(
        { status: "needs_confirmation", confirmation_id: "c-proj-1", expires_in_seconds: 300, impact: "Enable browser for Portal?" },
        { status: 202 },
      );
    }
    if (String(url) === "/api/v1/confirm") {
      if (body?.confirmation_id === "c-prof-1") {
        return Response.json({ status: "ok", result: { ...PROFILE, write_policy: "confirm_each" } });
      }
      if (body?.confirmation_id === "c-proj-1") {
        return Response.json({ status: "ok", result: { project_id: "p1", browser: true } });
      }
    }
    if (String(url) === "/api/v1/browser/login_complete") {
      return Response.json({ status: "ok", result: { ...PROFILE, login_state: "logged_in" } });
    }
    return Response.json({ status: "error", error: { code: "not_found", message: "unexpected" } }, { status: 404 });
  }));

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<BrowserSettingsSection />));
    const saveProfileBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Save profile policy")!;
    await act(async () => saveProfileBtn.click());
    const dialog = host.querySelector('[role="dialog"]');
    expect(dialog?.textContent).toContain("Update profile-a?");
    const confirmBtn = [...dialog!.querySelectorAll("button")].find((b) => b.textContent === "Confirm")!;
    await act(async () => confirmBtn.click());
    expect(calls.some((c) => c.url === "/api/v1/confirm" && c.body?.confirmation_id === "c-prof-1")).toBe(true);
    expect(host.textContent).toContain("Profile saved");

    const projSwitch = host.querySelector<HTMLButtonElement>('[role="switch"][aria-label="Enable browser for Portal"]')!;
    await act(async () => projSwitch.click());
    const projDialog = host.querySelector('[role="dialog"]');
    expect(projDialog?.textContent).toContain("Enable browser for Portal?");
    const projConfirm = [...projDialog!.querySelectorAll("button")].find((b) => b.textContent === "Confirm")!;
    await act(async () => projConfirm.click());
    expect(calls.some((c) => c.url === "/api/v1/confirm" && c.body?.confirmation_id === "c-proj-1")).toBe(true);

    const loginBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Mark login complete")!;
    await act(async () => loginBtn.click());
    expect(calls.some((c) => c.url === "/api/v1/browser/login_complete")).toBe(true);
    expect(host.textContent).toContain("Login: logged_in");
  } finally {
    act(() => root.unmount());
  }
});

it("loads /api/v1/browser/settings_get, toggles Mode C via settings_update, controls desktop daemon, and approves pending Mode C items", async () => {
  const calls: { url: string; body?: Record<string, unknown> }[] = [];
  let desktopOn = true;
  let daemonRunning = false;
  const startMock = vi.fn(async () => {
    daemonRunning = true;
    return { ok: true, running: true };
  });
  const stopMock = vi.fn(async () => {
    daemonRunning = false;
    return { ok: true, running: false };
  });
  const statusMock = vi.fn(async () => ({ running: daemonRunning }));
  (window as unknown as { looperDesktop?: unknown }).looperDesktop = {
    desktopService: { status: statusMock, start: startMock, stop: stopMock },
  };

  let grants = [
    {
      grant_request_id: "gr-1",
      bundle_id: "com.example.Notes",
      scope: "read",
      owner_key: "manager:default",
      expires_at: 999999,
    },
  ];
  let confirmations = [
    {
      confirmation_id: "dc-1",
      binding_hash: "hash-abc",
      effect: "activate",
      bundle_id: "com.example.Notes",
      ref: "e2",
      role: "AXButton",
      is_secure: false,
      requires_foreground: true,
      model_stated_purpose: "Click Save",
      bound_arguments: {},
      owner_key: "manager:default",
      expires_at: 999999,
    },
  ];

  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    calls.push({ url: String(url), body });
    if (String(url) === "/api/v1/browser/settings_get") {
      return Response.json({
        status: "ok",
        result: { enabled: true, user_chrome: false, desktop: desktopOn, retention_days: 7 },
      });
    }
    if (String(url) === "/api/v1/browser/settings_update") {
      desktopOn = Boolean(body?.desktop ?? desktopOn);
      return Response.json({
        status: "ok",
        result: { enabled: true, user_chrome: false, desktop: desktopOn, retention_days: 7 },
      });
    }
    if (String(url) === "/api/v1/browser/profile_get") {
      return Response.json({ status: "ok", result: PROFILE });
    }
    if (String(url) === "/api/v1/browser/sessions_list") {
      return Response.json({ status: "ok", result: { sessions: [] } });
    }
    if (String(url) === "/api/v1/project_admin/list") {
      return Response.json({ status: "ok", result: { projects: [] } });
    }
    if (String(url) === "/api/v1/browser/confirmations_list") {
      return Response.json({ status: "ok", result: { confirmations: [] } });
    }
    if (String(url) === "/api/v1/browser/desktop_pending_list") {
      return Response.json({ status: "ok", result: { grants, confirmations } });
    }
    if (String(url) === "/api/v1/browser/desktop_grant_decide") {
      grants = [];
      return Response.json({ status: "ok", result: { status: "ok", grant_request_id: "gr-1" } });
    }
    if (String(url) === "/api/v1/browser/desktop_confirm") {
      confirmations = [];
      return Response.json({ status: "ok", result: { status: "ok", confirmation_id: "dc-1" } });
    }
    return Response.json({ status: "error", error: { code: "not_found", message: "unexpected" } }, { status: 404 });
  }));

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<BrowserSettingsSection />));
    expect(calls.some((c) => c.url === "/api/v1/browser/settings_get")).toBe(true);
    expect(host.textContent).toContain("接管本地 Chrome");
    expect(host.textContent).toContain("macOS 原生桌面控制 Computer Use");
    expect(host.textContent).toContain("未启动");
    expect(host.textContent).toContain("com.example.Notes");
    expect(host.textContent).toContain("Click Save");

    // Start desktop-service daemon via Looper.app bridge.
    const startBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "启动桌面服务")!;
    await act(async () => startBtn.click());
    expect(startMock).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("运行中");

    // Stop desktop-service daemon via Looper.app bridge.
    const stopBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "停止桌面服务")!;
    await act(async () => stopBtn.click());
    expect(stopMock).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("未启动");

    // Approve pending desktop grant and confirmation.
    const approveButtons = [...host.querySelectorAll("button")].filter((b) => b.textContent === "批准");
    expect(approveButtons.length).toBe(2);
    await act(async () => approveButtons[0]!.click());
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/desktop_grant_decide" &&
          c.body?.grant_request_id === "gr-1" &&
          c.body?.decision === "approve",
      ),
    ).toBe(true);

    const remainingApprove = [...host.querySelectorAll("button")].find((b) => b.textContent === "批准")!;
    await act(async () => remainingApprove.click());
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/desktop_confirm" &&
          c.body?.confirmation_id === "dc-1" &&
          c.body?.expected_binding_hash === "hash-abc",
      ),
    ).toBe(true);

    // Toggle Mode C off and save -> calls /api/v1/browser/settings_update.
    const desktopSwitch = host.querySelector<HTMLButtonElement>(
      '[role="switch"][aria-label="macOS 原生桌面控制 Computer Use"]',
    )!;
    await act(async () => desktopSwitch.click());
    const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "保存浏览器设置")!;
    await act(async () => saveBtn.click());
    expect(calls.some((c) => c.url === "/api/v1/browser/settings_update" && c.body?.desktop === false)).toBe(true);
  } finally {
    delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
    act(() => root.unmount());
  }
});
