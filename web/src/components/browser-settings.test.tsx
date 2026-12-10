// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { BrowserSettingsSection } from "@/components/browser-settings";
import { SETTINGS_PAGES, isSettingsPage } from "@/lib/settings-pages";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => vi.unstubAllGlobals());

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

it("loads disabled state via capability settings and enables Mode A after confirmation", async () => {
  const calls: { url: string; method: string; body?: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    calls.push({ url: String(url), method, body });
    if (String(url) === "/api/v1/system/capability_settings" && body?.action === "get") {
      return Response.json({ status: "ok", result: OFF_SETTINGS });
    }
    if (String(url) === "/api/v1/system/capability_settings" && body?.action === "update") {
      return Response.json({ status: "ok", result: ON_SETTINGS });
    }
    if (String(url) === "/api/v1/browser/profile_get") {
      return Response.json({ status: "ok", result: PROFILE });
    }
    if (String(url) === "/api/v1/browser/sessions_list") {
      return Response.json({ status: "ok", result: { sessions: [] } });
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
    expect(dialog?.textContent).toContain("Enable Mode A managed browser");
    const confirmBtn = [...dialog!.querySelectorAll("button")].find((b) => b.textContent === "Confirm")!;
    await act(async () => confirmBtn.click());

    expect(calls.some((c) => c.url === "/api/v1/system/capability_settings" && c.body?.action === "update")).toBe(true);
    expect(calls.some((c) => c.url === "/api/v1/browser/profile_get")).toBe(true);
    expect(host.textContent).toContain("Saved: Enabled");
    expect(host.textContent).toContain("Profile Policy (profile-a)");
  } finally {
    act(() => root.unmount());
  }
});

it("confirms profile policy updates and marks login complete", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    calls.push(String(url));
    if (String(url) === "/api/v1/system/capability_settings") {
      return Response.json({ status: "ok", result: ON_SETTINGS });
    }
    if (String(url) === "/api/v1/browser/profile_get") {
      return Response.json({ status: "ok", result: PROFILE });
    }
    if (String(url) === "/api/v1/browser/sessions_list") {
      return Response.json({ status: "ok", result: { sessions: [] } });
    }
    if (String(url) === "/api/v1/browser/profile_update") {
      return Response.json(
        { status: "needs_confirmation", confirmation_id: "c-prof-1", expires_in_seconds: 300, impact: "Update profile-a?" },
        { status: 202 },
      );
    }
    if (String(url) === "/api/v1/confirm") {
      const body = JSON.parse(String(init?.body ?? "{}"));
      expect(body.confirmation_id).toBe("c-prof-1");
      return Response.json({ status: "ok", result: { ...PROFILE, write_policy: "confirm_each" } });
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
    expect(calls).toContain("/api/v1/confirm");
    expect(host.textContent).toContain("Profile saved");

    const loginBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Mark login complete")!;
    await act(async () => loginBtn.click());
    expect(calls).toContain("/api/v1/browser/login_complete");
    expect(host.textContent).toContain("Login: logged_in");
  } finally {
    act(() => root.unmount());
  }
});
